from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, overload


@overload
async def gather_limited_ordered[T, R](
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    *,
    concurrency: int,
    return_exceptions: Literal[False] = False,
) -> list[R]: ...


@overload
async def gather_limited_ordered[T, R](
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    *,
    concurrency: int,
    return_exceptions: Literal[True],
) -> list[R | BaseException]: ...


async def gather_limited_ordered[T, R](
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    *,
    concurrency: int,
    return_exceptions: bool = False,
) -> list[R] | list[R | BaseException]:
    if not items:
        return []
    if concurrency < 1:
        msg = "concurrency must be at least 1"
        raise ValueError(msg)

    semaphore = asyncio.Semaphore(min(concurrency, len(items)))

    async def run_one(item: T) -> R:
        async with semaphore:
            return await worker(item)

    if return_exceptions:
        results = await asyncio.gather(
            *(run_one(item) for item in items),
            return_exceptions=True,
        )
        return list(results)

    results = await asyncio.gather(*(run_one(item) for item in items))
    return list(results)
