from __future__ import annotations

import asyncio

import pytest

from jobili.detail_fetch import DetailFetchCoalescer
from jobili.models import JobDetail


def _detail() -> JobDetail:
    return JobDetail(
        provider_id="eluta",
        provider_job_id="12345",
        title="Engineer",
        employer="Employer",
    )


async def _get_or_fetch(coalescer: DetailFetchCoalescer, factory):
    return await coalescer.get_or_fetch(
        provider_id="eluta",
        provider_job_id="12345",
        detail_url=None,
        provider_apply_url=None,
        external_apply_url=None,
        factory=factory,
    )


@pytest.mark.asyncio
async def test_detail_fetch_coalescer_preserves_shared_fetch_when_one_waiter_is_cancelled() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    calls = 0
    coalescer = DetailFetchCoalescer()

    async def factory() -> JobDetail:
        nonlocal calls
        calls += 1
        started.set()
        try:
            await release.wait()
            return _detail()
        finally:
            cancelled.set()

    first = asyncio.create_task(_get_or_fetch(coalescer, factory))
    follower = asyncio.create_task(_get_or_fetch(coalescer, factory))
    await started.wait()
    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower
    assert not cancelled.is_set()

    release.set()
    assert (await first).title == "Engineer"
    assert calls == 1
    await coalescer.close()


@pytest.mark.asyncio
async def test_detail_fetch_coalescer_cancels_underlying_fetch_when_last_waiter_is_cancelled() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    coalescer = DetailFetchCoalescer()

    async def factory() -> JobDetail:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    task = asyncio.create_task(_get_or_fetch(coalescer, factory))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=0.2)
    await coalescer.close()


@pytest.mark.asyncio
async def test_detail_fetch_coalescer_does_not_cache_failures() -> None:
    calls = 0
    coalescer = DetailFetchCoalescer()

    async def factory() -> JobDetail:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return _detail()

    with pytest.raises(RuntimeError, match="boom"):
        await _get_or_fetch(coalescer, factory)
    assert (await _get_or_fetch(coalescer, factory)).title == "Engineer"
    assert calls == 2
    await coalescer.close()
