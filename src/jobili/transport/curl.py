from __future__ import annotations

from curl_cffi.const import CurlOpt
from curl_cffi.requests import AsyncSession


def create_chrome_curl_session(*, max_clients: int = 10) -> AsyncSession:
    return AsyncSession(impersonate="chrome", trust_env=False, max_clients=max_clients)


def create_route_curl_session(*, proxy: str, max_clients: int = 4, max_response_bytes: int = 5_000_000) -> AsyncSession:
    """A Chrome-fingerprint ``curl_cffi`` session pinned to exactly one proxy.

    The proxy is a session default *and* is passed again on every request by the route session, so
    no request can be sent without it. ``trust_env=False`` ignores ``HTTP(S)_PROXY``/``NO_PROXY``
    environment variables (a ``NO_PROXY`` match would otherwise connect directly). Redirects are
    never followed by libcurl (the route session validates each hop itself), libcurl retries are
    off, and ``MAXFILESIZE_LARGE`` aborts an oversized body during the transfer.

    ``Connection: keep-alive`` is sent explicitly, as Chrome does over HTTP/1.1. The impersonation
    profile assumes HTTP/2 and omits it, and an HTTP/1.0-era front such as Eluta's Squid 2.7 then
    answers ``Connection: close``: every request paid a new TCP + SOCKS + TLS setup through the
    exit, about 3x the latency of BrowserOxide's reused connection (measured live, 2026-10-19).
    libcurl drops the header on HTTP/2, where it is not allowed.

    ``HTTPPROXYTUNNEL`` makes libcurl reach a plain ``http://`` target through an HTTP proxy with
    ``CONNECT`` too, as BrowserOxide does, instead of handing the proxy the request to forward. A
    forwarding public proxy listed as "transparent" adds ``X-Forwarded-For`` with this machine's
    address; inside a tunnel it only relays bytes. A proxy that refuses ``CONNECT`` to port 80 fails
    the request, which is a route failure like any other.
    """
    return AsyncSession(
        impersonate="chrome",
        trust_env=False,
        max_clients=max_clients,
        headers={"Connection": "keep-alive"},
        proxy=proxy,
        allow_redirects=False,
        retry=0,
        curl_options={CurlOpt.MAXFILESIZE_LARGE: max_response_bytes, CurlOpt.HTTPPROXYTUNNEL: 1},
    )
