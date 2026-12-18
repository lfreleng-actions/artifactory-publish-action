# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Loopback HTTPS fixture for Artifactory REST API tests."""

from __future__ import annotations

import hashlib
import http.server
import json
import pathlib
import ssl
import subprocess
import tempfile
import threading
from typing import ClassVar, final, override
from urllib.parse import urlsplit


@final
class ArtifactoryHandler(http.server.BaseHTTPRequestHandler):
    """Record API requests and emulate repository and storage endpoints."""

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

    def do_GET(self) -> None:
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

    def do_PUT(self) -> None:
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
class ArtifactoryFixture:
    """Manage a trusted loopback TLS server for a test class."""

    def __init__(self, temporary_root: pathlib.Path) -> None:
        self.tls_dir = tempfile.TemporaryDirectory(dir=temporary_root)
        tls_path = pathlib.Path(self.tls_dir.name)
        self.cert = tls_path / "cert.pem"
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
                str(self.cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), ArtifactoryHandler
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def close(self) -> None:
        """Stop the server and remove the temporary certificate."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tls_dir.cleanup()
