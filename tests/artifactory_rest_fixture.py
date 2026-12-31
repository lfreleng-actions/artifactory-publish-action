# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Loopback HTTPS fixture for Artifactory REST API tests."""

from __future__ import annotations

import hashlib
import http.server
import json
import pathlib
import select
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from typing import ClassVar, cast, final, override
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
    omit_sha256: ClassVar[bool] = False
    drop_put_response: ClassVar[bool] = False
    response_delay: ClassVar[float] = 0
    response_trickle_delay: ClassVar[float] = 0
    truncated_responses: ClassVar[int] = 0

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
        if self.response_delay:
            time.sleep(self.response_delay)
        body = b"" if value is None else json.dumps(value).encode()
        try:
            self.send_response(status)
            if body:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                if self.truncated_responses:
                    type(self).truncated_responses -= 1
                    self.close_connection = True
                    _ = self.wfile.write(body[: max(1, len(body) // 2)])
                    return
                if self.response_trickle_delay:
                    for byte in body:
                        _ = self.wfile.write(bytes((byte,)))
                        self.wfile.flush()
                        time.sleep(self.response_trickle_delay)
                else:
                    _ = self.wfile.write(body)
        except OSError:
            return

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
                checksums: dict[str, str] = {}
                if not self.omit_sha256:
                    checksums["sha256"] = hashlib.sha256(content).hexdigest()
                self._send(
                    200,
                    {"checksums": checksums},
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
        if self.drop_put_response:
            self.close_connection = True
            connection = cast(socket.socket, self.connection)
            connection.shutdown(socket.SHUT_RDWR)
            connection.close()
            return
        self._send(status, {"ok": True} if status < 400 else {"errors": []})

    @override
    def log_message(self, format: str, *args: object) -> None:
        """Keep unittest output quiet."""


def make_server_tls(
    directory: pathlib.Path, subject_alt_name: str
) -> tuple[ssl.SSLContext, pathlib.Path]:
    """Create a test server context and its self-signed trust certificate."""
    cert = directory / "cert.pem"
    key = directory / "key.pem"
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
            f"/CN={subject_alt_name.partition(':')[2]}",
            "-addext",
            f"subjectAltName={subject_alt_name}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context, cert


@final
class ArtifactoryFixture:
    """Manage a trusted loopback TLS server for a test class."""

    def __init__(self, temporary_root: pathlib.Path) -> None:
        self.tls_dir = tempfile.TemporaryDirectory(dir=temporary_root)
        context, self.cert = make_server_tls(
            pathlib.Path(self.tls_dir.name), "IP:127.0.0.1"
        )
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), ArtifactoryHandler
        )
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


class ConnectProxyHandler(socketserver.BaseRequestHandler):
    """Record CONNECT requests and relay their tunneled traffic."""

    @override
    def handle(self) -> None:
        client = cast(socket.socket, self.request)
        client.settimeout(5)
        request = bytearray()
        while b"\r\n\r\n" not in request:
            chunk = client.recv(4096)
            if not chunk:
                return
            request.extend(chunk)
            if len(request) > 65536:
                return

        proxy = cast(ConnectProxyServer, self.server)
        proxy.requests.append(bytes(request))
        upstream = socket.create_connection(proxy.target, timeout=5)
        try:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            sockets = (client, upstream)
            while True:
                readable, _, _ = select.select(sockets, (), (), 5)
                if not readable:
                    return
                for source in readable:
                    destination = upstream if source is client else client
                    data = source.recv(65536)
                    if not data:
                        return
                    destination.sendall(data)
        finally:
            upstream.close()


class ConnectProxyServer(socketserver.ThreadingTCPServer):
    """Small test-only HTTP CONNECT proxy."""

    allow_reuse_address: bool = True
    daemon_threads: bool = True

    def __init__(self, address: tuple[str, int], target: tuple[str, int]) -> None:
        self.target: tuple[str, int] = target
        self.requests: list[bytes] = []
        super().__init__(address, ConnectProxyHandler)


class ConnectProxyFixture:
    """Manage a loopback HTTP or HTTPS CONNECT proxy for integration tests."""

    def __init__(
        self, target: tuple[str, int], tls_context: ssl.SSLContext | None = None
    ) -> None:
        self.server: ConnectProxyServer = ConnectProxyServer(("127.0.0.1", 0), target)
        if tls_context is not None:
            self.server.socket = tls_context.wrap_socket(
                self.server.socket, server_side=True
            )
        self.thread: threading.Thread = threading.Thread(
            target=self.server.serve_forever
        )
        self.thread.start()
        scheme = "https" if tls_context is not None else "http"
        self.url: str = f"{scheme}://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
