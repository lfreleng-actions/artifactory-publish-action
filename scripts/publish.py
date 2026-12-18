# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Publish a directory tree to Artifactory through its REST API."""

from __future__ import annotations

import html
import json
import os
import sys
import tempfile
from pathlib import Path

OUTPUT_LIMIT_BYTES = 1_000_000

sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish_rest import (  # noqa: E402  # pyright: ignore[reportImplicitRelativeImport]
    RestClient,
)
from publish_types import (  # noqa: E402  # pyright: ignore[reportImplicitRelativeImport]
    Config,
    ItemResult,
    PublishError,
    RemoteStateUnknown,
    SelectedFile,
)
from publish_validation import (  # noqa: E402  # pyright: ignore[reportImplicitRelativeImport]
    select_files,
    validate_config,
)


class Publisher:
    """Validate, select and publish files using Artifactory REST endpoints."""

    def __init__(self) -> None:
        self.selected: list[SelectedFile] = []
        self.results: list[ItemResult] = []
        self.config: Config | None = None
        self.client: RestClient | None = None
        self.error: str | None = None
        self.summary_enabled: bool = True
        self.summary_mode: str = "live"

    @staticmethod
    def _input(name: str, default: str = "") -> str:
        return os.environ.get(f"INPUT_{name.upper()}", default)

    @staticmethod
    def _boolean(name: str, default: str) -> bool:
        raw = Publisher._input(name, default)
        value = raw.strip().lower()
        if value not in ("true", "false"):
            raise PublishError(f"{name} must be 'true' or 'false', not '{raw}'")
        return value == "true"

    def validate(self) -> Config:
        """Validate all inputs and the source directory before any request."""
        return validate_config(self._input, self._boolean)

    def select(self, config: Config) -> list[SelectedFile]:
        """Build the sorted selection shared by preview and upload."""
        return select_files(config)

    def _repository_path(self, relative: str) -> str:
        if self.config is None:
            raise PublishError("publisher inputs are not initialized")
        segments = [self.config.repository]
        if self.config.upload_path:
            segments.extend(self.config.upload_path.split("/"))
        segments.extend(relative.split("/"))
        return "/".join(segments)

    def _mark_not_attempted(self, message: str) -> None:
        self.results = [
            ItemResult(item.relative, "not_attempted", reason="run_stopped")
            for item in self.selected
        ]
        self.error = message

    def _publish_selected_files(self) -> None:
        if self.client is None:
            raise PublishError("publisher client is not initialized")
        for item in self.selected:
            try:
                self.results.append(self.client.publish_file(item))
            except (PublishError, OSError) as exc:
                reason = (
                    "remote_state_unknown"
                    if isinstance(exc, RemoteStateUnknown)
                    else "transfer_failed"
                )
                self.results.append(
                    ItemResult(
                        item.relative,
                        "failed",
                        reason=reason,
                        detail=str(exc),
                    )
                )

    def run(self) -> int:
        """Run the action, writing outputs on success and handled failures."""
        self._read_summary_options()
        try:
            self.config = self.validate()
            self.selected = self.select(self.config)
            if self.config.dry_run:
                self.results = [
                    ItemResult(item.relative, "previewed") for item in self.selected
                ]
            else:
                self._mask_token(self.config.token)
                self.client = RestClient(self.config)
                try:
                    self.client.verify_repository()
                except (PublishError, OSError) as exc:
                    self._mark_not_attempted(str(exc))
                else:
                    self._publish_selected_files()
        except (PublishError, OSError) as exc:
            self.error = str(exc)

        if self.error is not None:
            self._error(self.error)
        self._write_results_and_outputs()
        self._write_summary()
        if self.error is not None or any(
            item.outcome == "failed" for item in self.results
        ):
            return 1
        return 0

    @staticmethod
    def _mask_token(token: str) -> None:
        if token:
            escaped = (
                token.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            )
            print(f"::add-mask::{escaped}", flush=True)

    @staticmethod
    def _escape_command(value: str) -> str:
        return (
            value.replace("%", "%25")
            .replace("\r", "%0D")
            .replace("\n", "%0A")
            .replace(":", "%3A")
        )

    @classmethod
    def _error(cls, message: str) -> None:
        print(f"::error::{cls._escape_command(message)}", file=sys.stderr)

    def _outcome(self) -> str:
        failed = any(item.outcome == "failed" for item in self.results)
        not_attempted = any(item.outcome == "not_attempted" for item in self.results)
        successful = any(
            item.outcome in ("published", "already_present") for item in self.results
        )
        if self.error is not None or failed or not_attempted:
            return "partial" if successful else "failed"
        if self.config is not None and self.config.dry_run:
            return "previewed"
        if self.results and all(
            item.outcome == "already_present" for item in self.results
        ):
            return "already_present"
        return "published"

    def _result_values(self) -> dict[str, str]:
        results_json = json.dumps(
            [item.as_json(self._repository_path(item.path)) for item in self.results],
            separators=(",", ":"),
        )
        published = [
            self._repository_path(item.path)
            for item in self.results
            if item.outcome == "published"
        ]
        failed = [
            self._repository_path(item.path)
            for item in self.results
            if item.outcome in ("failed", "not_attempted")
        ]
        counts = {
            "selected_count": len(self.selected),
            "already_present_count": sum(
                item.outcome == "already_present" for item in self.results
            ),
            "not_attempted_count": sum(
                item.outcome == "not_attempted" for item in self.results
            ),
            "publication_count": sum(
                item.outcome == "published" for item in self.results
            ),
            "failed_count": sum(
                item.outcome in ("failed", "not_attempted") for item in self.results
            ),
            "dry_run_count": sum(item.outcome == "previewed" for item in self.results),
        }
        values = {key: str(value) for key, value in counts.items()}
        values.update(
            {
                "outcome": self._outcome(),
                "results_path": self._write_results_file(results_json),
                "published_files": json.dumps(published, separators=(",", ":")),
                "failed_files": json.dumps(failed, separators=(",", ":")),
            }
        )
        values["results"] = ""
        output_size = sum(
            len(f"{key}={value}\n".encode("utf-16-le")) for key, value in values.items()
        )
        output_size -= len("results=\n".encode("utf-16-le"))
        output_size += len(f"results={results_json}\n".encode("utf-16-le"))
        if output_size <= OUTPUT_LIMIT_BYTES:
            values["results"] = results_json
        return values

    @staticmethod
    def _write_results_file(results_json: str) -> str:
        directory = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
        descriptor, name = tempfile.mkstemp(
            prefix="artifactory-publish-",
            suffix=".json",
            dir=directory,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as result_file:
            _ = result_file.write(results_json + "\n")
        return name

    def _write_results_and_outputs(self) -> None:
        values = self._result_values()
        output_path = os.environ.get("GITHUB_OUTPUT")
        if not output_path:
            return
        with Path(output_path).open("a", encoding="utf-8") as output:
            for key, value in values.items():
                _ = output.write(f"{key}={value}\n")

    def _write_summary(self) -> None:
        if not self.summary_enabled:
            return
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not summary_path:
            return
        published = sum(item.outcome == "published" for item in self.results)
        already_present = sum(
            item.outcome == "already_present" for item in self.results
        )
        not_attempted = sum(item.outcome == "not_attempted" for item in self.results)
        previewed = sum(item.outcome == "previewed" for item in self.results)
        failed = sum(
            item.outcome in ("failed", "not_attempted") for item in self.results
        )
        summary = (
            "## Artifactory publish\n\n"
            f"- Outcome: **{self._outcome()}**\n"
            f"- Target: <code>{self._summary_target()}</code>\n"
            f"- Mode: **{self.summary_mode}**\n"
            f"- Selected files: {len(self.selected)}\n"
            f"- Published files: {published}\n"
            f"- Already present: {already_present}\n"
            f"- Not attempted files: {not_attempted}\n"
            f"- Previewed files: {previewed}\n"
            f"- Not uploaded files: {failed}\n"
        )
        with Path(summary_path).open("a", encoding="utf-8") as summary_file:
            _ = summary_file.write(summary)

    def _read_summary_options(self) -> None:
        raw_summary = self._input("summary", "true").strip().lower()
        if raw_summary in ("true", "false"):
            self.summary_enabled = raw_summary == "true"
        raw_dry_run = self._input("dry_run", "false").strip().lower()
        if raw_dry_run == "true":
            self.summary_mode = "preview"
        elif raw_dry_run != "false":
            self.summary_mode = "invalid"

    def _summary_target(self) -> str:
        if self.config is None:
            return "unavailable (input validation failed)"
        url = self.config.url
        repository = self.config.repository
        upload_path = self.config.upload_path
        destination = f"{url}/artifactory/{repository}"
        if upload_path:
            destination += f"/{upload_path}"
        return (
            html.escape(destination, quote=True)
            .replace("\r", "&#13;")
            .replace("\n", "&#10;")
        )


def main() -> int:
    """Run the publisher."""
    return Publisher().run()


if __name__ == "__main__":
    raise SystemExit(main())
