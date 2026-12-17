from __future__ import annotations

from yarl import URL


def origin_url(url: str) -> str:
    parsed = URL(url)
    if parsed.scheme in {"http", "https"} and parsed.host:
        return str(parsed.with_path("/").with_query(None).with_fragment(None))
    return url
