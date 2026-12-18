# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Shared types and errors for the Artifactory REST publisher."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class PublishError(Exception):
    """An expected validation or remote service failure."""


class RequestFailure(PublishError):
    """An Artifactory request failed after the retry policy."""


class RemoteStateUnknown(RequestFailure):
    """An upload may have succeeded but its remote state could not be verified."""


@dataclass(frozen=True)
class Config:
    """Validated publisher inputs."""

    url: str
    host: str
    port: int
    base_path: str
    repository: str
    source: Path
    upload_path: str
    dry_run: bool
    token: str
    repository_format: str
    file_pattern: str
    if_exists: str
    summary: bool


@dataclass(frozen=True)
class SelectedFile:
    """A selected source file and its repository-relative name."""

    path: Path
    relative: str


@dataclass
class ItemResult:
    """The result of processing one selected file."""

    path: str
    outcome: str
    digest: str | None = None
    reason: str | None = None
    detail: str | None = None

    def as_json(self, destination: str) -> dict[str, str | None]:
        """Return the complete publishing-standard result object."""
        return {
            "id": self.path,
            "source": self.path,
            "destination": destination,
            "outcome": self.outcome,
            "digest": self.digest,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class Response:
    """A small Artifactory API response."""

    status: int
    body: bytes
