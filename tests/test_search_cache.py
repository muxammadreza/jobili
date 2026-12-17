from __future__ import annotations

import asyncio

import pytest

from jobili.models import JobResultItem
from jobili.search_cache import SearchResultCache


def _item(index: int) -> JobResultItem:
    return JobResultItem(jobId=f"j_{index}", title=f"Job {index}", employer="Employer")


@pytest.mark.asyncio
async def test_search_cache_coalesces_100_identical_cold_calls() -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()
    cache = SearchResultCache(ttl_seconds=60, maxsize=32)

    async def factory(_limit: int) -> list[JobResultItem]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return [_item(i) for i in range(10)]

    tasks = [asyncio.create_task(cache.get_or_fill("Developer", "Vancouver BC", 7, factory)) for _ in range(100)]
    await started.wait()
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert all(len(result) == 7 for result in results)
    await cache.close()


@pytest.mark.asyncio
async def test_search_cache_follower_cancellation_does_not_cancel_shared_fill() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    cache = SearchResultCache(ttl_seconds=60, maxsize=32)

    async def factory(_limit: int) -> list[JobResultItem]:
        started.set()
        await release.wait()
        return [_item(1)]

    first = asyncio.create_task(cache.get_or_fill("developer", None, 5, factory))
    follower = asyncio.create_task(cache.get_or_fill("developer", None, 5, factory))
    await started.wait()
    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower
    release.set()

    assert len(await first) == 1
    await cache.close()


@pytest.mark.asyncio
async def test_search_cache_failed_fill_is_not_cached() -> None:
    calls = 0
    cache = SearchResultCache(ttl_seconds=60, maxsize=32)

    async def factory(_limit: int) -> list[JobResultItem]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return [_item(1)]

    with pytest.raises(RuntimeError, match="boom"):
        await cache.get_or_fill("developer", None, 5, factory)
    assert len(await cache.get_or_fill("developer", None, 5, factory)) == 1
    assert calls == 2
    await cache.close()


@pytest.mark.asyncio
async def test_search_cache_ttl_expiry_refills() -> None:
    calls = 0
    cache = SearchResultCache(ttl_seconds=0.02, maxsize=32)

    async def factory(_limit: int) -> list[JobResultItem]:
        nonlocal calls
        calls += 1
        return [_item(calls)]

    await cache.get_or_fill("developer", None, 5, factory)
    await asyncio.sleep(0.03)
    result = await cache.get_or_fill("developer", None, 5, factory)

    assert calls == 2
    assert result[0].title == "Job 2"
    await cache.close()


@pytest.mark.asyncio
async def test_search_cache_buckets_max_results_to_opensearch_page() -> None:
    calls = 0
    requested_limits: list[int] = []
    cache = SearchResultCache(ttl_seconds=60, maxsize=32)

    async def factory(limit: int) -> list[JobResultItem]:
        nonlocal calls
        calls += 1
        requested_limits.append(limit)
        return [_item(i) for i in range(limit)]

    first = await cache.get_or_fill("developer", "Vancouver", 3, factory)
    second = await cache.get_or_fill("DEVELOPER", "  vancouver  ", 9, factory)
    third = await cache.get_or_fill("developer", "Vancouver", 11, factory)

    assert len(first) == 3
    assert len(second) == 9
    assert len(third) == 11
    assert calls == 2
    assert requested_limits == [10, 20]
    await cache.close()


@pytest.mark.asyncio
async def test_search_cache_zero_ttl_does_not_retain_completed_result() -> None:
    calls = 0
    cache = SearchResultCache(ttl_seconds=0.0, maxsize=32)

    async def factory(_limit: int) -> list[JobResultItem]:
        nonlocal calls
        calls += 1
        return [_item(calls)]

    first = await cache.get_or_fill("developer", None, 5, factory)
    second = await cache.get_or_fill("developer", None, 5, factory)

    assert calls == 2
    assert first[0].title == "Job 1"
    assert second[0].title == "Job 2"
    await cache.close()
