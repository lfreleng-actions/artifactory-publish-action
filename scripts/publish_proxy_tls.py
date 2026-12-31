# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Carry Artifactory's TLS session inside a TLS connection to a proxy."""

from __future__ import annotations

import ssl
from collections.abc import Buffer, Callable
from functools import partial
from typing import NamedTuple, TypeVar, final, override

_T = TypeVar("_T")


class _Tunnel(NamedTuple):
    session: ssl.SSLObject
    incoming: ssl.MemoryBIO
    outgoing: ssl.MemoryBIO


@final
class ProxyTLSSocket(ssl.SSLSocket):
    """Keep socket file and timeout semantics while layering TLS over CONNECT."""

    _tunnel: _Tunnel | None = None

    def start_tunnel(self, context: ssl.SSLContext, hostname: str) -> None:
        """Negotiate the origin's TLS session over the established proxy tunnel."""
        incoming = ssl.MemoryBIO()
        outgoing = ssl.MemoryBIO()
        session = context.wrap_bio(incoming, outgoing, server_hostname=hostname)
        tunnel = _Tunnel(session, incoming, outgoing)
        self._exchange(tunnel, session.do_handshake)
        self._tunnel = tunnel

    def _flush_tunnel(self, tunnel: _Tunnel) -> None:
        if data := tunnel.outgoing.read():
            super().sendall(data)

    def _exchange(self, tunnel: _Tunnel, operation: Callable[[], _T]) -> _T:
        while True:
            try:
                result = operation()
            except ssl.SSLWantReadError:
                self._flush_tunnel(tunnel)
                if data := super().recv(16384):
                    _ = tunnel.incoming.write(data)
                else:
                    tunnel.incoming.write_eof()
            except ssl.SSLWantWriteError:
                self._flush_tunnel(tunnel)
            else:
                self._flush_tunnel(tunnel)
                return result

    @override
    def sendall(self, data: Buffer, flags: int = 0) -> None:
        tunnel = self._tunnel
        if tunnel is None:
            super().sendall(data, flags)
            return
        if flags:
            raise ValueError("send flags are not supported over a TLS tunnel")
        with memoryview(data).cast("B") as view:
            offset = 0
            while offset < len(view):
                offset += self._exchange(
                    tunnel, partial(tunnel.session.write, view[offset:])
                )

    @override
    def recv_into(
        self, buffer: Buffer, nbytes: int | None = None, flags: int = 0
    ) -> int:
        tunnel = self._tunnel
        if tunnel is None:
            return super().recv_into(buffer, nbytes, flags)
        if flags:
            raise ValueError("receive flags are not supported over a TLS tunnel")
        with memoryview(buffer).cast("B") as view:
            size = len(view) if nbytes is None else min(nbytes, len(view))
            try:
                data = self._exchange(tunnel, partial(tunnel.session.read, size))
            except ssl.SSLEOFError:
                # Match SSLSocket's default EOF behavior for HTTP response readers.
                return 0
            view[: len(data)] = data
            return len(data)
