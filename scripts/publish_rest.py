# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Artifactory REST transport and per-file publication policy."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast, final
from urllib.parse import quote, quote_from_bytes

RETRY_DELAYS = (2, 4, 8)
RETRY_ATTEMPTS = 4
CHUNK_SIZE = 1024 * 1024
SOCKET_TIMEOUT_SECONDS = 30
REQUEST_DEADLINE_SECONDS = 300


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


@final
class RestClient:
    """Authenticated REST client with bounded retries and streaming PUTs."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def _request_target(self, endpoint: str) -> str:
        return f"{self.config.base_path}/artifactory/{endpoint}"

    def _upload_is_stored(self, endpoint: str, expected_sha256: str) -> bool | None:
        """Return the confirmed upload state, or None when it cannot be known."""
        try:
            response = self.request("GET", endpoint)
            if response.status == 404:
                return False
            if response.status != 200:
                return None
            value = self._response_json(response)
        except (OSError, PublishError):
            return None
        checksums = value.get("checksums")
        if not isinstance(checksums, dict):
            return None
        remote_sha256 = cast(dict[object, object], checksums).get("sha256")
        if not isinstance(remote_sha256, str):
            return None
        return remote_sha256.lower() == expected_sha256

    @staticmethod
    def _encoded_path(path: str) -> str:
        return "/".join(
            quote_from_bytes(segment.encode("utf-8", errors="surrogateescape"), safe="")
            for segment in path.split("/")
        )

    @staticmethod
    def _send_body(
        connection: http.client.HTTPSConnection,
        body_path: Path,
        started_at: float,
    ) -> None:
        with body_path.open("rb") as source:
            while chunk := source.read(CHUNK_SIZE):
                request_socket = connection.sock
                if request_socket is not None:
                    remaining = REQUEST_DEADLINE_SECONDS - (
                        time.monotonic() - started_at
                    )
                    if remaining <= 0:
                        raise TimeoutError("request deadline exceeded")
                    _ = request_socket.settimeout(
                        min(SOCKET_TIMEOUT_SECONDS, remaining)
                    )
                connection.send(chunk)

    def _request_headers(
        self,
        body_path: Path | None,
        checksums: dict[str, str] | None,
    ) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "Accept": "application/json",
            "Connection": "close",
        }
        if body_path is not None:
            headers["Content-Type"] = "application/octet-stream"
            headers["Content-Length"] = str(body_path.stat().st_size)
            if checksums is not None:
                headers["X-Checksum-Sha256"] = checksums["sha256"]
                headers["X-Checksum-Sha1"] = checksums["sha1"]
                headers["X-Checksum"] = checksums["md5"]
        return headers

    def _request_once(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body_path: Path | None,
        reconcile_upload: tuple[str, str] | None,
        started_at: float,
    ) -> Response:
        remaining = REQUEST_DEADLINE_SECONDS - (time.monotonic() - started_at)
        if remaining <= 0:
            raise RequestFailure("request deadline exceeded")
        connection = http.client.HTTPSConnection(
            self.config.host,
            self.config.port,
            context=ssl.create_default_context(),
            timeout=min(SOCKET_TIMEOUT_SECONDS, remaining),
        )
        active_socket: list[socket.socket | None] = [None]

        def abort_request(
            active_connection: http.client.HTTPSConnection,
            request_sockets: list[socket.socket | None],
        ) -> None:
            request_socket = request_sockets[0]
            if request_socket is not None:
                try:
                    request_socket.shutdown(socket.SHUT_RDWR)
                except OSError as exc:
                    logging.getLogger(__name__).debug(
                        "could not interrupt request socket at deadline: %s", exc
                    )
            active_connection.close()

        deadline_timer = threading.Timer(
            remaining, abort_request, args=(connection, active_socket)
        )
        deadline_timer.daemon = True
        deadline_timer.start()
        try:
            connection.putrequest(method, target, skip_accept_encoding=True)
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            active_socket[0] = connection.sock
            response: http.client.HTTPResponse | None = None
            if body_path is not None:
                try:
                    self._send_body(connection, body_path, started_at)
                except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                    try:
                        response = connection.getresponse()
                    except (
                        OSError,
                        http.client.HTTPException,
                        ssl.SSLError,
                    ) as response_error:
                        raise exc from response_error
                    if 400 <= response.status < 500:
                        return Response(status=response.status, body=b"")
            if response is None:
                response = connection.getresponse()
            if reconcile_upload is not None and response.status >= 500:
                stored = self._upload_is_stored(*reconcile_upload)
                if stored is True:
                    return Response(status=201, body=b"")
                if stored is None:
                    raise RemoteStateUnknown(
                        "remote state unknown after upload failure"
                    )
            if 400 <= response.status < 500:
                return Response(status=response.status, body=b"")
            result_body = bytearray()
            while chunk := response.read(CHUNK_SIZE):
                result_body.extend(chunk)
            if time.monotonic() - started_at >= REQUEST_DEADLINE_SECONDS:
                raise TimeoutError("request deadline exceeded")
            return Response(status=response.status, body=bytes(result_body))
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            if reconcile_upload is not None:
                deadline_timer.cancel()
                connection.close()
                stored = self._upload_is_stored(*reconcile_upload)
                if stored is True:
                    return Response(status=201, body=b"")
                if stored is None:
                    raise RemoteStateUnknown(
                        "remote state unknown after upload failure"
                    ) from exc
            raise
        finally:
            deadline_timer.cancel()
            connection.close()

    def request(
        self,
        method: str,
        endpoint: str,
        body_path: Path | None = None,
        checksums: dict[str, str] | None = None,
        reconcile_upload: tuple[str, str] | None = None,
    ) -> Response:
        """Send an authenticated API request, retrying connection and 5xx errors."""
        target = self._request_target(endpoint)
        started_at = time.monotonic()
        headers = self._request_headers(body_path, checksums)
        last_error: str | None = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                result = self._request_once(
                    method,
                    target,
                    headers,
                    body_path,
                    reconcile_upload,
                    started_at,
                )
                if result.status < 500:
                    return result
                last_error = f"Artifactory returned HTTP {result.status}"
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                last_error = f"connection failed: {exc}"

            if attempt < RETRY_ATTEMPTS - 1 and attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])

        raise RequestFailure(last_error or "Artifactory request failed")

    @staticmethod
    def _response_json(response: Response) -> dict[str, object]:
        try:
            value = cast(object, json.loads(response.body))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RequestFailure("Artifactory returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise RequestFailure("Artifactory returned an invalid response")
        return cast(dict[str, object], value)

    def verify_repository(self) -> None:
        """Confirm the target exists and has the requested local format."""
        encoded_repository = quote(self.config.repository, safe="")
        response = self.request("GET", f"api/repositories/{encoded_repository}")
        if response.status == 404:
            raise PublishError(f"repository '{self.config.repository}' was not found")
        if response.status != 200:
            raise RequestFailure(f"repository check failed with HTTP {response.status}")
        repository = self._response_json(response)
        if str(repository.get("rclass", "")).lower() == "remote":
            raise PublishError(
                f"repository '{self.config.repository}' must not be remote"
            )
        package_type = str(repository.get("packageType", "")).lower()
        if package_type != self.config.repository_format:
            raise PublishError(
                f"repository '{self.config.repository}' has packageType '{package_type}', expected '{self.config.repository_format}'"
            )

    @staticmethod
    def _checksums(path: Path) -> dict[str, str]:
        hashes = {
            "sha256": hashlib.sha256(),
            "sha1": hashlib.sha1(),
            "md5": hashlib.md5(),
        }
        with path.open("rb") as source:
            while chunk := source.read(CHUNK_SIZE):
                for digest in hashes.values():
                    digest.update(chunk)
        return {name: digest.hexdigest() for name, digest in hashes.items()}

    def repository_path(self, relative: str) -> str:
        """Return the unescaped repository path used in action outputs."""
        segments = [self.config.repository]
        if self.config.upload_path:
            segments.extend(self.config.upload_path.split("/"))
        segments.extend(relative.split("/"))
        return "/".join(segments)

    def _storage_path(self, relative: str) -> str:
        return self._encoded_path(f"api/storage/{self.repository_path(relative)}")

    def _upload_path(self, relative: str) -> str:
        return self._encoded_path(self.repository_path(relative))

    def publish_file(self, selected: SelectedFile) -> ItemResult:
        """Check existence and publish one selected file if required."""
        checksums = self._checksums(selected.path)
        storage_endpoint = self._storage_path(selected.relative)
        storage = self.request("GET", storage_endpoint)
        if storage.status == 200:
            if self.config.if_exists == "overwrite":
                pass
            else:
                value = self._response_json(storage)
                remote_checksums = value.get("checksums")
                if not isinstance(remote_checksums, dict):
                    return ItemResult(
                        selected.relative,
                        "failed",
                        reason="remote_state_unknown",
                        detail="Storage response did not contain checksums",
                    )
                checksums_value = cast(dict[str, object], remote_checksums)
                remote_sha256 = checksums_value.get("sha256")
                if not isinstance(remote_sha256, str):
                    return ItemResult(
                        selected.relative,
                        "failed",
                        reason="remote_state_unknown",
                        detail="Storage response did not contain SHA-256",
                    )
                identical = remote_sha256.lower() == checksums["sha256"]
                if self.config.if_exists == "skip_identical" and identical:
                    return ItemResult(
                        selected.relative,
                        "already_present",
                        reason="exists_identical",
                    )
                if self.config.if_exists == "fail":
                    reason = "exists_identical" if identical else "exists_different"
                    return ItemResult(selected.relative, "failed", reason=reason)
                if self.config.if_exists == "skip_identical":
                    return ItemResult(
                        selected.relative,
                        "failed",
                        reason="exists_different",
                    )
        elif storage.status != 404:
            return ItemResult(
                selected.relative,
                "failed",
                reason=(
                    "rejected" if 400 <= storage.status < 500 else "transfer_failed"
                ),
                detail=f"Artifactory returned HTTP {storage.status}",
            )

        response = self.request(
            "PUT",
            self._upload_path(selected.relative),
            body_path=selected.path,
            checksums=checksums,
            reconcile_upload=(storage_endpoint, checksums["sha256"]),
        )
        if response.status not in (200, 201):
            return ItemResult(
                selected.relative,
                "failed",
                reason=(
                    "rejected" if 400 <= response.status < 500 else "transfer_failed"
                ),
                detail=f"Artifactory returned HTTP {response.status}",
            )
        return ItemResult(
            selected.relative,
            "published",
            digest=f"sha256:{checksums['sha256']}",
        )
