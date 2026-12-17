from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jobili.egress.errors import EgressSourceError
from jobili.egress.manual import ManualProxySource, parse_proxy_file_text


def test_parser_ignores_blank_comments_normalizes_socks5_and_assigns_capabilities() -> None:
    routes = parse_proxy_file_text(
        "\n# comment\n"
        "http://203.0.113.10:8080\n"
        "https://203.0.113.11:8443\n"
        "socks4://203.0.113.12:1080\n"
        "socks4a://203.0.113.13:1080\n"
        "socks5://user:p%40ss@example.com:1080\n"
    )

    assert [route.scheme for route in routes] == ["http", "https", "socks4", "socks4a", "socks5h"]
    assert [route.supports_browser for route in routes] == [True, False, False, False, True]
    assert all(route.supports_static for route in routes)
    assert routes[-1].url == "socks5h://user:p%40ss@example.com:1080"
    assert "user" not in routes[-1].id
    assert "p%40ss" not in routes[-1].id
    assert "p@ss" not in routes[-1].id


def test_parser_deduplicates_canonical_urls_and_credential_variant_ids_are_secret_blind() -> None:
    routes = parse_proxy_file_text(
        "socks5://alpha:first@example.com:1080\n"
        "socks5h://alpha:first@example.com:1080\n"
        "socks5h://beta:second@example.com:1080\n"
    )

    assert len(routes) == 2
    assert len({route.id for route in routes}) == 2
    for route in routes:
        assert "alpha" not in route.id
        assert "beta" not in route.id
        assert "first" not in route.id
        assert "second" not in route.id


def test_invalid_line_reports_only_line_number_and_sanitized_reason() -> None:
    secret = "super-secret-proxy-pass"
    with pytest.raises(EgressSourceError) as exc_info:
        parse_proxy_file_text(f"http://user:{secret}@example.com:not-a-port\n")

    message = str(exc_info.value)
    assert "line 1" in message
    assert secret not in message
    assert "user" not in message
    assert "example.com" not in message


@pytest.mark.asyncio
async def test_missing_default_file_is_empty_but_explicit_nondefault_is_error(tmp_path: Path) -> None:
    default = ManualProxySource(tmp_path / "proxy.txt", default_path=tmp_path / "proxy.txt")
    assert await default.start() == ()

    explicit = ManualProxySource(tmp_path / "custom.txt", default_path=tmp_path / "proxy.txt")
    with pytest.raises(EgressSourceError, match="does not exist"):
        await explicit.start()


@pytest.mark.asyncio
async def test_runtime_refresh_deletion_or_malformed_content_raises_but_valid_empty_clears(tmp_path: Path) -> None:
    path = tmp_path / "proxy.txt"
    path.write_text("http://203.0.113.10:8080\n", encoding="utf-8")
    source = ManualProxySource(path, default_path=path)
    assert len(await source.start()) == 1

    path.unlink()
    with pytest.raises(EgressSourceError, match="reload"):
        await source.refresh()

    path.write_text("not-a-proxy\n", encoding="utf-8")
    with pytest.raises(EgressSourceError, match="line 1"):
        await source.refresh()

    path.write_text("# deliberately empty\n", encoding="utf-8")
    assert await source.refresh() == ()


@pytest.mark.asyncio
async def test_watch_uses_parent_directory_and_only_refreshes_for_target_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "proxy.txt"
    calls: list[Path] = []
    refreshed = asyncio.Event()

    async def fake_awatch(watched: Path, **_: object):
        calls.append(watched)
        yield {(1, str(tmp_path / "other.txt"))}
        yield {(2, str(path))}

    monkeypatch.setattr("jobili.egress.manual.awatch", fake_awatch)
    source = ManualProxySource(path, default_path=path)

    async def callback() -> None:
        refreshed.set()

    await source.watch(callback)

    assert calls == [tmp_path]
    assert refreshed.is_set()


@pytest.mark.asyncio
async def test_watch_propagates_cancellation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "proxy.txt"
    entered = asyncio.Event()

    async def fake_awatch(_: Path, **__: object):
        entered.set()
        await asyncio.Event().wait()
        yield set()

    monkeypatch.setattr("jobili.egress.manual.awatch", fake_awatch)
    source = ManualProxySource(path, default_path=path)
    task = asyncio.create_task(source.watch(lambda: asyncio.sleep(0)))
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
