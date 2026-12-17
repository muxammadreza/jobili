"""In-process HTTP origin and SOCKS5/HTTP proxies for deterministic egress tests.

Nothing here touches the network beyond 127.0.0.1. The SOCKS5 proxy records the address type and
host of every CONNECT, which is how tests prove that hostnames are resolved at the proxy (remote
DNS, ATYP 0x03) and never by this machine. The origin records every request it serves, which is how
tests prove that nothing reached it except through the proxy.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

Handler = Callable[["OriginRequest"], "Awaitable[OriginResponse] | OriginResponse"]


@dataclass(frozen=True, slots=True)
class OriginRequest:
    method: str
    target: str
    headers: dict[str, str]
    peer: str

    @property
    def path(self) -> str:
        if self.target.startswith(("http://", "https://")):
            # Absolute-form request line (an HTTP proxy forwarding to us).
            rest = self.target.split("://", 1)[1]
            return "/" + rest.split("/", 1)[1] if "/" in rest else "/"
        return self.target


@dataclass(slots=True)
class OriginResponse:
    status: int = 200
    body: str | bytes = ""
    headers: dict[str, str] = field(default_factory=dict)
    delay_seconds: float = 0.0


_REASONS = {
    200: "OK",
    301: "Moved",
    302: "Found",
    303: "See Other",
    307: "Temporary",
    308: "Permanent",
    403: "Forbidden",
    404: "Not Found",
    429: "Too Many Requests",
    500: "Error",
    503: "Unavailable",
}


class LocalOrigin:
    """Minimal HTTP/1.1 origin; ``routes`` maps a path (no query) to a handler or response."""

    def __init__(self) -> None:
        self.routes: dict[str, Handler | OriginResponse] = {}
        self.requests: list[OriginRequest] = []
        self._server: asyncio.base_events.Server | None = None
        self.port = 0

    async def __aenter__(self) -> LocalOrigin:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 1.0)

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = str(writer.get_extra_info("peername"))
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                method, target, _version = line.decode("latin-1").strip().split(" ", 2)
                headers: dict[str, str] = {}
                while True:
                    header = await reader.readline()
                    if header in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = header.decode("latin-1").partition(":")
                    headers[name.strip().casefold()] = value.strip()
                request = OriginRequest(method, target, headers, peer)
                self.requests.append(request)
                response = await self._respond(request)
                if response.delay_seconds:
                    await asyncio.sleep(response.delay_seconds)
                body = response.body.encode() if isinstance(response.body, str) else response.body
                head = [f"HTTP/1.1 {response.status} {_REASONS.get(response.status, 'Status')}"]
                merged = {"content-type": "text/html; charset=utf-8", **response.headers}
                merged["content-length"] = str(len(body))
                head.extend(f"{name}: {value}" for name, value in merged.items())
                writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
                await writer.drain()
        except (ConnectionError, ValueError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()

    async def _respond(self, request: OriginRequest) -> OriginResponse:
        handler = self.routes.get(request.path.split("?", 1)[0])
        if handler is None:
            return OriginResponse(404, "missing")
        if isinstance(handler, OriginResponse):
            return handler
        result = handler(request)
        if asyncio.iscoroutine(result):
            return await result
        return result  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class SocksConnect:
    atyp: int  # 0x01 IPv4, 0x03 domain name (remote DNS), 0x04 IPv6
    host: str
    port: int


class LocalSocks5Proxy:
    """SOCKS5 (no auth, CONNECT only). Every hostname is "resolved" here, to ``target_host``."""

    def __init__(self, *, target_host: str = "127.0.0.1", target_port: int | None = None) -> None:
        self.target_host = target_host
        self.target_port = target_port
        self.connects: list[SocksConnect] = []
        self.refuse = False
        self._server: asyncio.base_events.Server | None = None
        self.port = 0
        self._tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> LocalSocks5Proxy:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for task in tuple(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 1.0)

    @property
    def url(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            version, methods = await reader.readexactly(2)
            await reader.readexactly(methods)
            writer.write(b"\x05\x00")
            await writer.drain()
            _ver, _cmd, _rsv, atyp = await reader.readexactly(4)
            if atyp == 0x01:
                host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
            elif atyp == 0x03:
                length = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(length)).decode()
            else:
                host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
            (port,) = struct.unpack("!H", await reader.readexactly(2))
            self.connects.append(SocksConnect(atyp, host, port))
            if self.refuse or version != 5:
                writer.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                await writer.drain()
                writer.close()
                return
            upstream_reader, upstream_writer = await asyncio.open_connection(self.target_host, self.target_port or port)
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", port))
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            writer.close()
            return
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer), return_exceptions=True)


@dataclass(frozen=True, slots=True)
class HttpProxyRequest:
    method: str
    target: str


class LocalHttpConnectProxy:
    """HTTP proxy that tunnels ``CONNECT`` to ``target_port`` and records every request line.

    A request in absolute form (``GET http://host/path``) is how a client asks a proxy to forward a
    plain-HTTP request itself; a transparent public proxy rewrites those and adds the client's address
    (``X-Forwarded-For``). This proxy records them and answers 502 without forwarding, so a test can
    prove a client only ever tunnels.
    """

    def __init__(self, *, target_host: str = "127.0.0.1", target_port: int | None = None) -> None:
        self.target_host = target_host
        self.target_port = target_port
        self.requests: list[HttpProxyRequest] = []
        self._server: asyncio.base_events.Server | None = None
        self.port = 0

    async def __aenter__(self) -> LocalHttpConnectProxy:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 1.0)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def forwarded(self) -> list[HttpProxyRequest]:
        return [request for request in self.requests if request.method != "CONNECT"]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            method, target, _version = line.decode("latin-1").strip().split(" ", 2)
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass
            self.requests.append(HttpProxyRequest(method, target))
            if method != "CONNECT":
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            _host, _, port = target.rpartition(":")
            upstream_reader, upstream_writer = await asyncio.open_connection(
                self.target_host, self.target_port or int(port)
            )
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        except (ConnectionError, ValueError, asyncio.IncompleteReadError, OSError):
            writer.close()
            return
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer), return_exceptions=True)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


async def unused_local_port() -> int:
    """A port with nothing listening (bound then released)."""
    server = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return int(port)
