from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path

from watchfiles import awatch
from yarl import URL

from jobili.proxy import ProxyEndpoint

from .errors import EgressSourceError

_CAPABILITIES: dict[str, tuple[bool, bool]] = {
    "http": (True, True),
    "https": (True, False),
    "socks4": (True, False),
    "socks4a": (True, False),
    "socks5": (True, True),
    "socks5h": (True, True),
}


def parse_proxy_file_text(text: str) -> tuple[ProxyEndpoint, ...]:
    parsed: list[tuple[str, URL, bool, bool]] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            url = URL(line)
            scheme = url.scheme.lower()
            if scheme not in _CAPABILITIES:
                raise ValueError("unsupported proxy scheme")
            if url.host is None or url.port is None:
                raise ValueError("proxy URL must include host and port")
            if url.path not in {"", "/"} or url.query_string or url.fragment:
                raise ValueError("proxy URL must not include path, query, or fragment")
            if scheme == "socks5":
                scheme = "socks5h"
                url = url.with_scheme(scheme)
            supports_static, supports_browser = _CAPABILITIES[scheme]
            parsed.append((str(url), url, supports_static, supports_browser))
        except Exception as exc:
            reason = "invalid proxy URL"
            if isinstance(exc, ValueError) and str(exc) in {
                "unsupported proxy scheme",
                "proxy URL must include host and port",
                "proxy URL must not include path, query, or fragment",
            }:
                reason = str(exc)
            raise EgressSourceError("manual", f"invalid proxy line {line_number}: {reason}") from exc

    unique: dict[str, tuple[URL, bool, bool]] = {}
    for canonical, url, supports_static, supports_browser in parsed:
        unique.setdefault(canonical, (url, supports_static, supports_browser))

    grouped: dict[tuple[str, str, int], list[tuple[str, URL, bool, bool]]] = defaultdict(list)
    for canonical, (url, supports_static, supports_browser) in unique.items():
        assert url.host is not None and url.port is not None
        grouped[(url.scheme, url.host, url.port)].append(
            (canonical, url, supports_static, supports_browser)
        )

    routes: list[ProxyEndpoint] = []
    for identity in sorted(grouped):
        scheme, host, port = identity
        endpoint_digest = hashlib.sha256(f"{scheme}|{host}|{port}".encode()).hexdigest()[:12]
        variants = sorted(grouped[identity], key=lambda item: item[0])
        for ordinal, (canonical, _url, supports_static, supports_browser) in enumerate(
            variants,
            start=1,
        ):
            suffix = "" if len(variants) == 1 else f"-{ordinal:02d}"
            routes.append(
                ProxyEndpoint(
                    id=f"manual-{endpoint_digest}{suffix}",
                    url=canonical,
                    source="manual",
                    supports_static=supports_static,
                    supports_browser=supports_browser,
                )
            )
    return tuple(routes)


class ManualProxySource:
    source = "manual"
    deduplicate_exit_ips = False
    qualification_attempts = 2

    def __init__(self, path: Path, *, default_path: Path = Path("proxy.txt")) -> None:
        self._path = path
        self._default_path = default_path
        self._started = False
        self._closed = False

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        if not self._path.exists():
            if self._path == self._default_path:
                self._started = True
                return ()
            raise EgressSourceError("manual", "configured proxy file does not exist")
        routes = self._read_routes(reload=False)
        self._started = True
        return routes

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        if not self._path.exists():
            raise EgressSourceError("manual", "proxy file reload failed because the file is missing")
        return self._read_routes(reload=True)

    async def watch(self, refresh_callback: Callable[[], Awaitable[None]]) -> None:
        parent = self._path.parent
        async for changes in awatch(parent):
            if any(Path(changed_path).name == self._path.name for _, changed_path in changes):
                await refresh_callback()

    async def close(self) -> None:
        self._closed = True

    def _read_routes(self, *, reload: bool) -> tuple[ProxyEndpoint, ...]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            phase = "reload" if reload else "startup"
            raise EgressSourceError("manual", f"proxy file {phase} failed") from exc
        return parse_proxy_file_text(text)
