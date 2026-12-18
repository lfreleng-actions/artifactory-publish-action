# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the standard-library Artifactory REST publisher."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import pathlib
import ssl
import subprocess
import tempfile
import threading
import unittest
from typing import ClassVar, cast, final, override
from urllib.parse import urlsplit

ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLISHER = ROOT / "scripts" / "publish.py"


@final
class ArtifactoryHandler(http.server.BaseHTTPRequestHandler):
    """A small HTTPS Artifactory API stand-in."""

    requests: ClassVar[list[dict[str, object]]] = []
    stored: ClassVar[dict[str, bytes]] = {}
    repository: ClassVar[dict[str, str]] = {
        "rclass": "local",
        "packageType": "maven",
    }
    repository_missing: ClassVar[bool] = False
    status_queues: ClassVar[dict[str, list[int]]] = {}

    def _record(self, body: bytes = b"") -> None:
        self.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "headers": dict(self.headers.items()),
                "body": body,
            }
        )

    def _send(self, status: int, value: object = None) -> None:
        body = b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            _ = self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._record()
        path = urlsplit(self.path).path
        if path == "/artifactory/api/repositories/repo":
            if self.repository_missing:
                self._send(404, {"errors": []})
            else:
                self._send(200, self.repository)
            return
        if path.startswith("/artifactory/api/storage/repo/"):
            target = "/artifactory/repo/" + path.removeprefix(
                "/artifactory/api/storage/repo/"
            )
            content = self.stored.get(target)
            if content is None:
                self._send(404, {"errors": []})
            else:
                self._send(
                    200,
                    {
                        "checksums": {
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    },
                )
            return
        self._send(404, {"errors": []})

    def do_PUT(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self._record(body)
        queue = self.status_queues.get("PUT", [])
        status = queue.pop(0) if queue else 201
        if status in (200, 201):
            self.stored[urlsplit(self.path).path] = body
        self._send(status, {"ok": True} if status < 400 else {"errors": []})

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep unittest output quiet."""


@final
class RestPublisherTests(unittest.TestCase):
    """Exercise publisher behavior against a local TLS server."""

    server: ClassVar[http.server.ThreadingHTTPServer]
    server_thread: ClassVar[threading.Thread]
    url: ClassVar[str]
    tls_dir: ClassVar[tempfile.TemporaryDirectory[str]]
    cert: ClassVar[pathlib.Path]

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
            dir=ROOT / "tests"
        )
        self.temp_path: pathlib.Path = pathlib.Path(self.temp.name)
        self.source: pathlib.Path = self.temp_path / "files"
        self.output: pathlib.Path = self.temp_path / "github-output"
        self.summary: pathlib.Path = self.temp_path / "summary"

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.tls_dir = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        tls_path = pathlib.Path(cls.tls_dir.name)
        cls.cert = tls_path / "cert.pem"
        key = tls_path / "key.pem"
        _ = subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cls.cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), ArtifactoryHandler
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.url = f"https://127.0.0.1:{cls.server.server_address[1]}"
        cls.server_thread = threading.Thread(target=cls.server.serve_forever)
        cls.server_thread.start()

    @classmethod
    @override
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join()
        cls.tls_dir.cleanup()

    @override
    def setUp(self) -> None:
        self.temp.cleanup()
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.temp_path = pathlib.Path(self.temp.name)
        self.source = self.temp_path / "files"
        self.source.mkdir()
        _ = (self.source / "artifact.jar").write_bytes(b"jar-content")
        self.output = self.temp_path / "github-output"
        self.summary = self.temp_path / "summary"
        ArtifactoryHandler.requests = []
        ArtifactoryHandler.stored = {}
        ArtifactoryHandler.repository = {"rclass": "local", "packageType": "maven"}
        ArtifactoryHandler.repository_missing = False
        ArtifactoryHandler.status_queues = {}

    @override
    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_publisher(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        self.assertTrue(
            PUBLISHER.exists(), "REST publisher has not been implemented yet"
        )
        env = os.environ.copy()
        env.update(
            {
                "INPUT_ARTIFACTORY_URL": self.url,
                "INPUT_REPOSITORY_NAME": "repo",
                "INPUT_FILES_PATH": str(self.source),
                "INPUT_ACCESS_TOKEN": "test-token",
                "INPUT_UPLOAD_PATH": "",
                "INPUT_DRY_RUN": "false",
                "INPUT_REPOSITORY_FORMAT": "maven",
                "INPUT_FILE_PATTERN": "*",
                "INPUT_IF_EXISTS": "skip_identical",
                "INPUT_SUMMARY": "false",
                "GITHUB_OUTPUT": str(self.output),
                "GITHUB_STEP_SUMMARY": str(self.summary),
                "RUNNER_TEMP": str(self.temp_path),
                "SSL_CERT_FILE": str(self.cert),
            }
        )
        env.update(overrides)
        return subprocess.run(
            ["python3", "-I", str(PUBLISHER)],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def outputs(self) -> dict[str, str]:
        values: dict[str, str] = {}
        if not self.output.exists():
            return values
        lines = self.output.read_text(encoding="utf-8").splitlines()
        index = 0
        while index < len(lines):
            key, separator, value = lines[index].partition("=")
            if separator:
                values[key] = value
            index += 1
        return values

    def result_items(self) -> list[dict[str, object]]:
        path = pathlib.Path(self.outputs()["results_path"])
        value = cast(
            list[object],
            json.loads(path.read_text(encoding="utf-8")),
        )
        items: list[dict[str, object]] = []
        for raw_item in value:
            if not isinstance(raw_item, dict):
                self.fail("results file must contain an array of objects")
            raw_fields = cast(dict[object, object], raw_item)
            item: dict[str, object] = {}
            for key, field_value in raw_fields.items():
                if not isinstance(key, str):
                    self.fail("result object keys must be strings")
                item[key] = field_value
            items.append(item)
        return items

    def assert_counts_consistent(self) -> None:
        outputs = self.outputs()
        items = self.result_items()
        self.assertEqual(int(outputs["selected_count"]), len(items))
        self.assertEqual(
            int(outputs["already_present_count"]),
            sum(item["outcome"] == "already_present" for item in items),
        )
        self.assertEqual(
            int(outputs["not_attempted_count"]),
            sum(item["outcome"] == "not_attempted" for item in items),
        )
        self.assertEqual(
            int(outputs["publication_count"]),
            sum(item["outcome"] == "published" for item in items),
        )
        self.assertEqual(
            int(outputs["failed_count"]),
            sum(item["outcome"] == "failed" for item in items),
        )
        self.assertEqual(
            int(outputs["selected_count"]),
            int(outputs["already_present_count"])
            + int(outputs["not_attempted_count"])
            + int(outputs["publication_count"])
            + int(outputs["failed_count"])
            + int(outputs["dry_run_count"]),
        )

    def test_validation_rejects_bad_inputs_before_network(self) -> None:
        cases = (
            {"INPUT_DRY_RUN": "maybe"},
            {"INPUT_ARTIFACTORY_URL": "http://example.test"},
            {"INPUT_ARTIFACTORY_URL": "https://."},
            {"INPUT_ARTIFACTORY_URL": "https://bad..host"},
            {"INPUT_ARTIFACTORY_URL": "https://-bad.host"},
            {"INPUT_ACCESS_TOKEN": "bad\u200btoken"},
            {"INPUT_REPOSITORY_NAME": "../bad"},
            {"INPUT_UPLOAD_PATH": "/absolute"},
            {"INPUT_UPLOAD_PATH": "one/../two"},
            {"INPUT_REPOSITORY_FORMAT": "helm"},
            {"INPUT_IF_EXISTS": "sometimes"},
            {"INPUT_SUMMARY": "maybe"},
            {"INPUT_FILES_PATH": ""},
            {"INPUT_FILES_PATH": str(self.temp_path / "missing")},
        )
        for overrides in cases:
            result = self.run_publisher(**overrides)
            self.assertNotEqual(result.returncode, 0, overrides)
            self.assertEqual(ArtifactoryHandler.requests, [], overrides)
            outputs = self.outputs()
            self.assertEqual(outputs["outcome"], "failed")
            self.assertEqual(outputs["selected_count"], "0")
            self.assertEqual(outputs["already_present_count"], "0")
            self.assertEqual(outputs["not_attempted_count"], "0")
            self.assertEqual(outputs["publication_count"], "0")
            self.assertEqual(outputs["failed_count"], "0")
            self.assertEqual(outputs["dry_run_count"], "0")
            self.assertEqual(self.result_items(), [])

    def test_missing_token_and_invalid_format_fail_before_requests(self) -> None:
        for overrides in (
            {"INPUT_ACCESS_TOKEN": ""},
            {"INPUT_REPOSITORY_FORMAT": "unsupported"},
        ):
            result = self.run_publisher(**overrides)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            self.assertEqual(self.outputs()["outcome"], "failed")

    def test_filesystem_validation_rejects_symlink_and_newline_name(self) -> None:
        outside = self.temp_path / "outside"
        _ = outside.write_text("outside", encoding="utf-8")
        (self.source / "link").symlink_to(outside)
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "link").unlink()
        _ = (self.source / "bad\nname").write_text("bad", encoding="utf-8")
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "bad\nname").unlink()
        os.mkfifo(self.source / "pipe")
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "pipe").unlink()
        newline_root = self.temp_path / "line\nbreak"
        newline_root.mkdir()
        (newline_root / "file").touch()
        result = self.run_publisher(INPUT_FILES_PATH=str(newline_root))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])

    def test_filesystem_validation_rejects_control_characters(self) -> None:
        for character in ("\t", "\r"):
            file_path = self.source / f"bad{character}file"
            file_path.touch()
            result = self.run_publisher()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            file_path.unlink()

            directory = self.source / f"bad{character}directory"
            directory.mkdir()
            (directory / "file").touch()
            result = self.run_publisher()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            (directory / "file").unlink()
            directory.rmdir()

    def test_symlinked_source_root_is_canonicalized(self) -> None:
        link = self.temp_path / "source-link"
        link.symlink_to(self.source, target_is_directory=True)
        result = self.run_publisher(
            INPUT_FILES_PATH=str(link),
            INPUT_DRY_RUN="true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["selected_count"], "1")
        self.assertEqual(ArtifactoryHandler.requests, [])

    def test_maven_and_generic_selection(self) -> None:
        _ = (self.source / "artifact.jar.sha1").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.md5").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.sha256").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.sha512").write_text("sum", encoding="utf-8")
        _ = (self.source / "signature.asc").write_text("sig", encoding="utf-8")
        result = self.run_publisher(INPUT_DRY_RUN="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [item["path"] for item in self.result_items()],
            ["artifact.jar", "signature.asc"],
        )
        self.assertEqual(self.outputs()["outcome"], "previewed")
        result = self.run_publisher(
            INPUT_DRY_RUN="true", INPUT_REPOSITORY_FORMAT="generic"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [item["path"] for item in self.result_items()],
            [
                "artifact.jar",
                "artifact.jar.md5",
                "artifact.jar.sha1",
                "artifact.jar.sha256",
                "artifact.jar.sha512",
                "signature.asc",
            ],
        )

    def test_dry_run_needs_no_token_and_makes_no_request(self) -> None:
        result = self.run_publisher(
            INPUT_DRY_RUN="true",
            INPUT_ACCESS_TOKEN="irrelevant\ntoken",
            INPUT_SUMMARY="true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ArtifactoryHandler.requests, [])
        self.assertEqual(self.outputs()["outcome"], "previewed")
        self.assertEqual(self.outputs()["selected_count"], "1")
        self.assertEqual(self.result_items()[0]["outcome"], "previewed")
        self.assert_counts_consistent()
        self.assertIn("Outcome: **previewed**", self.summary.read_text())

    def test_empty_selection_fails_and_sets_outputs(self) -> None:
        result = self.run_publisher(INPUT_FILE_PATTERN="*.pom")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        self.assertEqual(self.outputs()["outcome"], "failure")
        self.assertEqual(self.outputs()["selected_count"], "0")

    def test_repository_missing_or_wrong_type_stops_before_upload(self) -> None:
        for missing, metadata in (
            (True, {"rclass": "local", "packageType": "maven"}),
            (False, {"rclass": "remote", "packageType": "maven"}),
            (False, {"rclass": "local", "packageType": "generic"}),
        ):
            ArtifactoryHandler.requests = []
            ArtifactoryHandler.repository_missing = missing
            ArtifactoryHandler.repository = metadata
            result = self.run_publisher()
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(
                any(
                    request["method"] == "PUT"
                    for request in ArtifactoryHandler.requests
                )
            )
            self.assertEqual(self.outputs()["not_attempted_count"], "1")
            self.assertEqual(self.result_items()[0]["outcome"], "not_attempted")

    def test_identical_and_different_existing_files_obey_all_policies(self) -> None:
        target = "/artifactory/repo/artifact.jar"
        local = b"jar-content"
        for policy, remote, expected, success in (
            ("skip_identical", local, "already_present", True),
            ("fail", local, "failed", False),
            ("overwrite", local, "published", True),
            ("skip_identical", b"different", "failed", False),
            ("fail", b"different", "failed", False),
            ("overwrite", b"different", "published", True),
        ):
            ArtifactoryHandler.requests = []
            ArtifactoryHandler.stored = {target: remote}
            result = self.run_publisher(INPUT_IF_EXISTS=policy)
            self.assertEqual(result.returncode == 0, success, result.stderr)
            item = self.result_items()[0]
            self.assertEqual(item["outcome"], expected)
            if expected == "failed":
                self.assertIn(
                    str(item["reason"]),
                    ("exists_identical", "exists_different"),
                )
            if expected == "published":
                self.assertEqual(
                    item["digest"],
                    "sha256:" + hashlib.sha256(local).hexdigest(),
                )
            self.assert_counts_consistent()

    def test_upload_sends_bearer_and_all_checksum_headers(self) -> None:
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        request = next(
            entry for entry in ArtifactoryHandler.requests if entry["method"] == "PUT"
        )
        self.assertEqual(request["authorization"], "Bearer test-token")
        request_headers = request["headers"]
        if not isinstance(request_headers, dict):
            self.fail("request headers must be an object")
        raw_headers = cast(dict[str, str], request_headers)
        headers = {key.lower(): value for key, value in raw_headers.items()}
        content = b"jar-content"
        self.assertEqual(
            headers["x-checksum-sha256"], hashlib.sha256(content).hexdigest()
        )
        self.assertEqual(headers["x-checksum-sha1"], hashlib.sha1(content).hexdigest())
        self.assertEqual(headers["x-checksum"], hashlib.md5(content).hexdigest())
        self.assertEqual(request["body"], content)
        self.assertTrue(
            all(
                item["authorization"] == "Bearer test-token"
                for item in ArtifactoryHandler.requests
            )
        )
        self.assertEqual(self.outputs()["outcome"], "published")
        self.assertEqual(
            self.result_items()[0]["digest"],
            "sha256:" + hashlib.sha256(content).hexdigest(),
        )
        self.assert_counts_consistent()

    def test_retries_server_errors_but_not_client_errors(self) -> None:
        ArtifactoryHandler.status_queues = {"PUT": [503, 201]}
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            2,
        )
        ArtifactoryHandler.requests = []
        ArtifactoryHandler.stored = {}
        ArtifactoryHandler.status_queues = {"PUT": [400]}
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            1,
        )
        self.assertEqual(self.result_items()[0]["outcome"], "failed")

    def test_each_path_segment_is_percent_encoded(self) -> None:
        _ = (self.source / "a #&.jar").write_bytes(b"unusual")
        result = self.run_publisher(INPUT_UPLOAD_PATH="prefix")
        self.assertEqual(result.returncode, 0, result.stderr)
        upload = next(
            request["path"]
            for request in ArtifactoryHandler.requests
            if request["method"] == "PUT"
        )
        if not isinstance(upload, str):
            self.fail("request path must be a string")
        self.assertIn("/prefix/a%20%23%26.jar", upload)

    def test_output_values_are_injection_safe_and_secret_is_not_logged(self) -> None:
        name = "::warning::not-a-command.txt"
        (self.source / "artifact.jar").unlink()
        _ = (self.source / name).write_bytes(b"safe")
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("test-token"), 1)
        self.assertTrue(result.stdout.startswith("::add-mask::test-token\n"))
        output = self.output.read_text(encoding="utf-8")
        self.assertNotIn("\n::warning::not-a-command.txt", output)
        self.assertEqual(self.result_items()[0]["path"], name)

    def test_outputs_are_written_on_failure_and_counts_match_items(self) -> None:
        ArtifactoryHandler.repository_missing = True
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        outputs = self.outputs()
        for key in (
            "outcome",
            "selected_count",
            "already_present_count",
            "not_attempted_count",
            "results_path",
            "published_files",
            "failed_files",
        ):
            self.assertIn(key, outputs)
        self.assert_counts_consistent()


if __name__ == "__main__":
    _ = unittest.main()
