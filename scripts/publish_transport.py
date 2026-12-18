# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Deadline-aware HTTPS connection setup for the Artifactory publisher."""

from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
from typing import final, override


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
    ) -> None:
        super().__init__(host, port, context=context, timeout=timeout)
        self._deadline_at = deadline_at
        self._active_socket = active_socket
        self._socket_timeout = timeout
        self._tls_context = context

    def _set_socket_timeout(self, request_socket: socket.socket) -> None:
        remaining = self._deadline_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        request_socket.settimeout(min(self._socket_timeout, remaining))

    @override
    def connect(self) -> None:
        remaining = self._deadline_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")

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
                    socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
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
            active_connection_socket = request_socket
            try:
                self._set_socket_timeout(request_socket)
                request_socket.connect(address)
                tls_socket = self._tls_context.wrap_socket(
                    request_socket,
                    server_hostname=self.host,
                    do_handshake_on_connect=False,
                )
                self.sock = tls_socket
                self._active_socket[0] = tls_socket
                active_connection_socket = tls_socket
                self._set_socket_timeout(tls_socket)
                tls_socket.do_handshake()
                return
            except OSError as exc:
                active_connection_socket.close()
                self.sock = None
                self._active_socket[0] = None
                last_error = exc
        if last_error is not None:
            raise last_error
