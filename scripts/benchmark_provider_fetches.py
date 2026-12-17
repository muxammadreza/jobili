from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from jobili.browser.client import BrowserOxideClient
from jobili.config import settings
from jobili.egress import EgressRuntime
from jobili.providers.eluta.provider import ElutaProvider
from jobili.providers.eluta.routing import (
    build_eluta_detail_route_policy,
    build_eluta_search_route_policy,
)
from jobili.providers.jobbank.provider import JobBankProvider
from jobili.providers.workbc.provider import WorkBCProvider
from jobili.proxy import ProxyPool

MAX_PROVIDER_MS = 2000.0


@dataclass(frozen=True)
class Sample:
    provider: str
    operation: str
    ok: bool
    elapsed_ms: float
    count: int
    error_type: str | None = None


async def measure(provider: str, operation: str, func: Callable[[], Awaitable[Sequence[object]]]) -> Sample:
    started = time.perf_counter()
    try:
        result = await func()
        return Sample(provider, operation, True, round((time.perf_counter() - started) * 1000, 2), len(result))
    except Exception as exc:
        return Sample(provider, operation, False, round((time.perf_counter() - started) * 1000, 2), 0, type(exc).__name__)


async def main_async() -> int:
    browser = BrowserOxideClient()
    egress = EgressRuntime.from_settings(settings)
    startup_routes = await egress.start()
    proxy_pool = ProxyPool(
        startup_routes,
        cooldown_seconds=settings.jobili_proxy_cooldown_seconds,
        failure_threshold=settings.jobili_proxy_failure_threshold,
    )
    egress.attach_pool(proxy_pool)
    eluta = ElutaProvider(
        browser,
        proxy_pool=proxy_pool,
        search_route_policy=build_eluta_search_route_policy(settings),
        detail_route_policy=build_eluta_detail_route_policy(settings),
    )
    jobbank = JobBankProvider(browser)
    workbc = WorkBCProvider(route_pool=proxy_pool)
    try:
        samples = await asyncio.gather(
            measure("eluta", "search", lambda: eluta.search("developer", "Vancouver, BC", 10)),
            measure("jobbank", "search", lambda: jobbank.search("developer", None, 10)),
            measure("workbc", "search", lambda: workbc.search("developer", "Vancouver, BC", 10)),
        )
    finally:
        await eluta.close()
        await browser.close()
        await egress.close()

    failed = False
    for sample in samples:
        slow = False
        failed = failed or not sample.ok
        print(
            f"provider={sample.provider} operation={sample.operation} ok={sample.ok} "
            f"elapsed_ms={sample.elapsed_ms} count={sample.count} slow={slow} error_type={sample.error_type}"
        )
    print(f"provider_fetch_benchmark={'FAIL' if failed else 'PASS'} mode=measure_first")
    return 1 if failed else 0


def main() -> None:
    raise SystemExit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
