# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Validate publisher inputs and select source files."""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from publish_types import (  # pyright: ignore[reportImplicitRelativeImport]
    Config,
    PublishError,
    SelectedFile,
)

URL_PATTERN = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")
HOST_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
UPLOAD_PATH_PATTERN = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
MAVEN_CHECKSUMS = ("*.md5", "*.sha1", "*.sha256", "*.sha512")


class InputGetter(Protocol):
    """Read an action input, optionally with a default."""

    def __call__(self, name: str, default: str = "") -> str: ...


class BooleanGetter(Protocol):
    """Read and validate a boolean action input."""

    def __call__(self, name: str, default: str) -> bool: ...


def _walk_error(error: OSError) -> None:
    raise PublishError(f"cannot inspect files_path: {error}") from error


def _validate_tree(source: Path) -> None:
    for root, directories, filenames in os.walk(
        source,
        followlinks=False,
        onerror=_walk_error,
    ):
        for name in directories + filenames:
            if "\n" in name:
                raise PublishError(
                    "file names under files_path must not contain newlines"
                )
            if any(unicodedata.category(character) == "Cc" for character in name):
                raise PublishError(
                    "file and directory names must not contain control characters"
                )
            entry = Path(root) / name
            try:
                mode = entry.lstat().st_mode
            except OSError as exc:
                raise PublishError(f"cannot inspect files_path entry: {entry}") from exc
            if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                message = (
                    "files_path may hold only regular files and directories; found: {}"
                )
                raise PublishError(message.format(entry))


def validate_config(
    get_input: InputGetter,
    get_boolean: BooleanGetter,
) -> Config:
    """Validate all inputs and the source directory before any request."""
    raw_url = get_input("artifactory_url")
    if not URL_PATTERN.fullmatch(raw_url):
        raise PublishError("artifactory_url must be an https:// URL")

    parsed = urlsplit(raw_url)
    host = parsed.hostname or ""
    hostname = host[:-1] if host.endswith(".") else host
    if (
        not hostname
        or len(hostname) > 253
        or any(not HOST_LABEL_PATTERN.fullmatch(label) for label in hostname.split("."))
    ):
        raise PublishError("artifactory_url must be an https:// URL")
    try:
        port = parsed.port if parsed.port is not None else 443
    except ValueError as exc:
        raise PublishError("artifactory_url must be an https:// URL") from exc
    if not 1 <= port <= 65535:
        raise PublishError("artifactory_url must be an https:// URL")

    repository = get_input("repository_name")
    if not REPOSITORY_PATTERN.fullmatch(repository):
        raise PublishError(
            "repository_name must be a repository key such as libs-release-local"
        )

    raw_upload_path = get_input("upload_path")
    upload_path = (
        raw_upload_path[:-1] if raw_upload_path.endswith("/") else raw_upload_path
    )
    if upload_path and not UPLOAD_PATH_PATTERN.fullmatch(upload_path):
        raise PublishError(
            "upload_path must be a relative path such as org/opendaylight"
        )
    if "/../" in f"/{upload_path}/" or "/./" in f"/{upload_path}/":
        raise PublishError("upload_path must not contain . or .. segments")

    dry_run = get_boolean("dry_run", "false")
    summary = get_boolean("summary", "true")
    repository_format = get_input("repository_format", "maven")
    if repository_format not in ("maven", "generic"):
        raise PublishError("repository_format must be 'maven' or 'generic'")
    file_pattern = get_input("file_pattern", "*")
    if_exists = get_input("if_exists", "skip_identical")
    if if_exists not in ("fail", "skip_identical", "overwrite"):
        raise PublishError("if_exists must be 'fail', 'skip_identical' or 'overwrite'")

    raw_source = get_input("files_path")
    if not raw_source:
        raise PublishError("files_path is required")
    try:
        source = Path(raw_source).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PublishError(f"files_path is not a directory: '{raw_source}'") from exc
    if not source.is_dir():
        raise PublishError(f"files_path is not a directory: '{raw_source}'")
    if "\n" in str(source):
        raise PublishError("files_path must not contain newlines")
    _validate_tree(source)

    token = get_input("access_token") if not dry_run else ""
    if not dry_run and not token:
        raise PublishError("a live run needs access_token (dry_run is false)")
    if "\n" in token or "\r" in token:
        raise PublishError("access_token must not contain newlines")
    if not token.isascii():
        raise PublishError("access_token must contain only ASCII characters")

    return Config(
        url=raw_url.rstrip("/"),
        host=host,
        port=port,
        base_path=parsed.path.rstrip("/"),
        repository=repository,
        source=source,
        upload_path=upload_path,
        dry_run=dry_run,
        token=token,
        repository_format=repository_format,
        file_pattern=file_pattern,
        if_exists=if_exists,
        summary=summary,
    )


def select_files(config: Config) -> list[SelectedFile]:
    """Build the sorted selection shared by preview and upload."""
    files: list[SelectedFile] = []
    for root, _directories, filenames in os.walk(
        config.source,
        followlinks=False,
        onerror=_walk_error,
    ):
        for name in filenames:
            path = Path(root) / name
            relative = path.relative_to(config.source).as_posix()
            if not fnmatch.fnmatchcase(name, config.file_pattern):
                continue
            if config.repository_format == "maven" and any(
                fnmatch.fnmatchcase(name, pattern) for pattern in MAVEN_CHECKSUMS
            ):
                continue
            files.append(SelectedFile(path=path, relative=relative))
    files.sort(key=lambda item: os.fsencode(item.relative))
    if not files:
        raise PublishError(f"no files to upload under '{config.source}'")
    return files
