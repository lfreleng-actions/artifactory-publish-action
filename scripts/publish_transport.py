# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Deadline-aware HTTPS connection setup for the Artifactory publisher."""

from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
import urllib.request
from base64 import b64encode
from dataclasses import dataclass
from typing import final, override
from urllib.parse import unquote, urlsplit

from publish_proxy_tls import ProxyTLSSocket  # pyright: ignore[reportImplicitRelativeImport]


@final
@dataclass(frozen=True)
class HTTPSProxy:
    """A CONNECT proxy selected for an HTTPS destination."""

    host: str
    port: int
    use_tls: bool
    authorization: str | None


def environment_https_proxy(host: str) -> HTTPSProxy | None:
    """Return the configured CONNECT proxy unless the host is bypassed."""
    if urllib.request.proxy_bypass(host):
        return None

    proxies = urllib.request.getproxies()
    proxy_url = proxies.get("https") or proxies.get("all")
    if proxy_url is None:
        return None

    try:
        parsed = urlsplit(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    except ValueError as exc:
        raise OSError("invalid HTTPS proxy URL") from exc
    if parsed.scheme not in ("http", "https"):
        raise OSError("HTTPS proxy must use the http or https scheme")
    if (
        parsed.hostname is None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise OSError("invalid HTTPS proxy URL")
    use_tls = parsed.scheme == "https"
    try:
        port = parsed.port
    except ValueError as exc:
        raise OSError("invalid HTTPS proxy port") from exc
    if port is None:
        port = 443 if use_tls else 80
    if not 1 <= port <= 65535:
        raise OSError("invalid HTTPS proxy port")

    authorization = None
    if parsed.username is not None:
        credentials = f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
        encoded = b64encode(credentials.encode("utf-8")).decode("ascii")
        authorization = f"Basic {encoded}"
    return HTTPSProxy(parsed.hostname, port, use_tls, authorization)


@final
class DeadlineHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that bounds DNS and socket setup by one deadline."""

    def __init__(
        self,
        host: str,
        port: int,
        context: ssl.SSLContext,
        timeout: float,
        deadline_at: float,
        active_socket: list[socket.socket | None],
        proxy: HTTPSProxy | None = None,
    ) -> None:
        super().__init__(host, port, context=context, timeout=timeout)
        self._deadline_at = deadline_at
        self._active_socket = active_socket
        self._socket_timeout = timeout
        self._tls_context = context
        self._proxy = proxy

    def _set_socket_timeout(self, request_socket: socket.socket) -> None:
        remaining = self._deadline_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        request_socket.settimeout(min(self._socket_timeout, remaining))

    def _wrap_tls(
        self, request_socket: socket.socket, context: ssl.SSLContext, hostname: str
    ) -> ssl.SSLSocket:
        tls_socket = context.wrap_socket(
            request_socket, server_hostname=hostname, do_handshake_on_connect=False
        )
        self.sock = tls_socket
        self._active_socket[0] = tls_socket
        self._set_socket_timeout(tls_socket)
        tls_socket.do_handshake()
        return tls_socket

    def _discard_socket(self) -> None:
        """Close the failed socket without resetting the pending HTTP request."""
        active_socket = self._active_socket[0]
        if active_socket is not None:
            active_socket.close()
        self.sock = None
        self._active_socket[0] = None

    def _establish_tunnel(
        self, request_socket: socket.socket, authorization: str | None
    ) -> None:
        host = self.host
        authority = f"[{host}]:{self.port}" if ":" in host else f"{host}:{self.port}"
        lines = [
            f"CONNECT {authority} HTTP/1.1",
            f"Host: {authority}",
            "Proxy-Connection: Keep-Alive",
        ]
        if authorization is not None:
            lines.append(f"Proxy-Authorization: {authorization}")
        self._set_socket_timeout(request_socket)
        request_socket.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))

        response = bytearray()
        while b"\r\n\r\n" not in response:
            self._set_socket_timeout(request_socket)
            chunk = request_socket.recv(4096)
            if not chunk:
                raise OSError("proxy closed the connection before CONNECT completed")
            response.extend(chunk)
            if len(response) > 65536:
                raise OSError("proxy CONNECT response headers are too large")

        status_line = bytes(response).split(b"\r\n", 1)[0].split()
        if len(status_line) < 2 or status_line[1] != b"200":
            status = (
                status_line[1].decode("ascii", errors="replace")
                if len(status_line) > 1
                else "invalid"
            )
            raise OSError(f"proxy CONNECT failed with HTTP {status}")

    @override
    def connect(self) -> None:
        remaining = self._deadline_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")

        proxy = self._proxy
        connect_host = proxy.host if proxy is not None else self.host
        connect_port = proxy.port if proxy is not None else self.port
        proxy_context = None
        if proxy is not None and proxy.use_tls:
            proxy_context = ssl.create_default_context()
            proxy_context.sslsocket_class = ProxyTLSSocket

        addresses: list[
            tuple[
                socket.AddressFamily,
                socket.SocketKind,
                int,
                str,
                tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
            ]
        ] = []
        resolution_errors: list[OSError] = []
        resolved = threading.Event()

        def resolve() -> None:
            try:
                addresses.extend(
                    socket.getaddrinfo(
                        connect_host, connect_port, type=socket.SOCK_STREAM
                    )
                )
            except OSError as exc:
                resolution_errors.append(exc)
            finally:
                resolved.set()

        resolver = threading.Thread(target=resolve, daemon=True)
        resolver.start()
        if not resolved.wait(remaining):
            raise TimeoutError("request deadline exceeded during hostname resolution")
        if resolution_errors:
            raise resolution_errors[0]
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "hostname did not resolve")

        last_error: OSError | None = None
        for family, socktype, protocol, _, address in addresses:
            remaining = self._deadline_at - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request deadline exceeded")
            try:
                request_socket = socket.socket(family, socktype, protocol)
            except OSError as exc:
                last_error = exc
                continue
            self.sock = request_socket
            self._active_socket[0] = request_socket
            try:
                self._set_socket_timeout(request_socket)
                request_socket.connect(address)
                if proxy_context is not None:
                    request_socket = self._wrap_tls(
                        request_socket, proxy_context, connect_host
                    )
                if proxy is not None:
                    self._establish_tunnel(request_socket, proxy.authorization)
                if isinstance(request_socket, ProxyTLSSocket):
                    self._set_socket_timeout(request_socket)
                    request_socket.start_tunnel(self._tls_context, self.host)
                else:
                    _ = self._wrap_tls(request_socket, self._tls_context, self.host)
                return
            except OSError as exc:
                self._discard_socket()
                last_error = exc
        if last_error is not None:
            raise last_error
