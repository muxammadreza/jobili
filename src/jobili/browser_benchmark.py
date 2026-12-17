from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from jobili.browser.client import BrowserOxideClient
from jobili.config import settings
from jobili.egress import EgressRuntime
from jobili.providers.eluta.provider import ElutaProvider
from jobili.providers.eluta.routing import (
    build_eluta_detail_requirement,
    build_eluta_search_requirement,
)
from jobili.providers.jobbank.provider import JobBankProvider
from jobili.providers.workbc.provider import WorkBCProvider
from jobili.proxy import EgressRouter, ProxyPool
from jobili.transport.http import HttpTransport

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - fallback only used without dev deps installed.
    psutil = None

BLOCK_MARKERS = (
    "access denied",
    "attention required",
    "checking your browser",
    "cloudflare",
    "cf-chl",
    "datadome",
    "perimeterx",
    "captcha",
    "robot or human",
    "unusual traffic",
)


@dataclass(frozen=True)
class BenchmarkTarget:
    name: str
    url: str
    expected_pattern: str | None = None
    operation: Literal["fetch_text", "browser"] = "fetch_text"


@dataclass(frozen=True)
class BenchmarkSample:
    target: str
    url: str
    operation: str
    ok: bool
    duration_ms: float
    rss_delta_mb: float | None
    peak_rss_mb: float | None
    result_chars: int
    blocked_marker: str | None
    expected_matched: bool | None
    error: str | None


@dataclass(frozen=True)
class ProviderSmokeSample:
    provider: str
    operation: str
    ok: bool
    duration_ms: float
    result_count: int | None
    error: str | None


DEFAULT_TARGETS = (
    BenchmarkTarget(
        name="example",
        url="https://example.com/",
        expected_pattern=r"Example Domain",
    ),
    BenchmarkTarget(
        name="jobbank_search",
        url="https://www.jobbank.gc.ca/jobsearch/jobsearch?searchstring=developer&sort=D&page=1&fprov=BC",
        expected_pattern=r"(?is)(Job Bank|jobposting|jobs? found)",
    ),
)


def _rss_bytes() -> int | None:
    if psutil is None:
        return None
    process = psutil.Process()
    total = int(process.memory_info().rss)
    for child in process.children(recursive=True):
        try:
            total += int(child.memory_info().rss)
        except psutil.Error:
            continue
    return total


async def _sample_peak_rss(stop: asyncio.Event, interval_seconds: float = 0.05) -> int | None:
    peak = _rss_bytes()
    while not stop.is_set():
        await asyncio.sleep(interval_seconds)
        rss = _rss_bytes()
        if rss is not None:
            peak = max(peak or 0, rss)
    return peak


def _mb(value: int | None) -> float | None:
    if value is None:
        return None
    return round(value / 1024 / 1024, 2)


def _blocked_marker(text: str) -> str | None:
    lowered = text.lower()
    return next((marker for marker in BLOCK_MARKERS if marker in lowered), None)


async def _run_operation(client: BrowserOxideClient, target: BenchmarkTarget) -> str:
    if target.operation == "fetch_text":
        return await client.fetch_text_diagnostic_direct(target.url, session_key=f"benchmark_{target.name}")
    if target.operation == "browser":
        return (await client.navigate_diagnostic_direct(target.url, session_key=f"benchmark_{target.name}")).html
    msg = f"Unsupported operation {target.operation!r}"
    raise ValueError(msg)


async def _measure_sample(target: BenchmarkTarget) -> BenchmarkSample:
    client = BrowserOxideClient()
    baseline = _rss_bytes()
    stop = asyncio.Event()
    peak_task = asyncio.create_task(_sample_peak_rss(stop))
    started = time.perf_counter()
    text = ""
    error: str | None = None
    try:
        text = await _run_operation(client, target)
        ok = True
    except Exception as exc:  # benchmark must record failures, not crash the run.
        ok = False
        error = f"{type(exc).__name__}: {str(exc)[:600]}"
    finally:
        with suppress(Exception):
            await client.close()
        stop.set()
        peak = await peak_task

    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    final_rss = _rss_bytes()
    delta = None if baseline is None or final_rss is None else max(final_rss - baseline, 0)
    expected_matched = None
    if target.expected_pattern is not None and text:
        expected_matched = bool(re.search(target.expected_pattern, text))

    return BenchmarkSample(
        target=target.name,
        url=target.url,
        operation=target.operation,
        ok=ok,
        duration_ms=duration_ms,
        rss_delta_mb=_mb(delta),
        peak_rss_mb=_mb(peak),
        result_chars=len(text),
        blocked_marker=_blocked_marker(text) if text else None,
        expected_matched=expected_matched,
        error=error,
    )


async def run_benchmark(*, targets: list[BenchmarkTarget], rounds: int) -> list[BenchmarkSample]:
    samples: list[BenchmarkSample] = []
    for round_index in range(rounds):
        for target in targets:
            sample = await _measure_sample(target)
            samples.append(sample)
            status = "OK" if sample.ok else "FAIL"
            print(
                f"[{status}] engine=browser_oxide round={round_index + 1}/{rounds} "
                f"target={target.name} duration_ms={sample.duration_ms} chars={sample.result_chars} "
                f"peak_rss_mb={sample.peak_rss_mb} blocked={sample.blocked_marker} error={sample.error}"
            )
    return samples


async def _measure_provider_smoke(provider: str, operation: str, func: Any) -> ProviderSmokeSample:
    started = time.perf_counter()
    error: str | None = None
    result_count: int | None = None
    try:
        result = await func()
        ok = True
        if isinstance(result, list):
            result_count = len(result)
        elif result is None:
            result_count = 0
        else:
            result_count = 1
    except Exception as exc:
        ok = False
        error = f"{type(exc).__name__}: {str(exc)[:600]}"
    return ProviderSmokeSample(
        provider=provider,
        operation=operation,
        ok=ok,
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        result_count=result_count,
        error=error,
    )


async def run_provider_smoke() -> list[ProviderSmokeSample]:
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
        router=EgressRouter(proxy_pool),
        search_requirement=build_eluta_search_requirement(),
        detail_requirement=build_eluta_detail_requirement(),
    )
    jobbank = JobBankProvider(browser, router=EgressRouter(proxy_pool))
    workbc = WorkBCProvider(HttpTransport(router=EgressRouter(proxy_pool)))
    try:
        samples = [
            await _measure_provider_smoke("eluta", "search", lambda: eluta.search("developer", "Vancouver, BC", 10)),
            await _measure_provider_smoke("jobbank", "search", lambda: jobbank.search("developer", None, 10)),
            await _measure_provider_smoke("workbc", "search", lambda: workbc.search("developer", "Vancouver, BC", 10)),
        ]
    finally:
        await eluta.close()
        await browser.close()
        await egress.close()
    for sample in samples:
        status = "OK" if sample.ok else "FAIL"
        print(
            f"[{status}] provider={sample.provider} operation={sample.operation} "
            f"duration_ms={sample.duration_ms} count={sample.result_count} error={sample.error}"
        )
    return samples


def summarize(samples: list[BenchmarkSample]) -> dict[str, Any]:
    durations = [sample.duration_ms for sample in samples if sample.ok]
    peak_rss_values = [sample.peak_rss_mb for sample in samples if sample.peak_rss_mb is not None]
    expected_known = [sample for sample in samples if sample.expected_matched is not None]
    return {
        "browser_oxide": {
            "total": len(samples),
            "ok": sum(1 for sample in samples if sample.ok),
            "blocked": sum(1 for sample in samples if sample.blocked_marker),
            "expected_matched": sum(1 for sample in expected_known if sample.expected_matched),
            "expected_known": len(expected_known),
            "median_duration_ms": round(statistics.median(durations), 2) if durations else None,
            "median_peak_rss_mb": round(statistics.median(peak_rss_values), 2) if peak_rss_values else None,
            "samples": [asdict(sample) for sample in samples],
        }
    }


def _parse_target(value: str) -> BenchmarkTarget:
    # Custom target format: name|url|optional-regex|optional-operation
    parts = value.split("|", 3)
    if len(parts) < 2:
        msg = "Custom target must be name|url or name|url|expected_regex or name|url|expected_regex|operation"
        raise argparse.ArgumentTypeError(msg)
    name, url = parts[0], parts[1]
    expected = parts[2] if len(parts) >= 3 and parts[2] else None
    operation: Literal["fetch_text", "browser"] = "fetch_text"
    if len(parts) == 4 and parts[3]:
        if parts[3] not in {"fetch_text", "browser"}:
            raise argparse.ArgumentTypeError("operation must be fetch_text or browser")
        operation = cast(Literal["fetch_text", "browser"], parts[3])
    return BenchmarkTarget(
        name=name,
        url=url,
        expected_pattern=expected,
        operation=operation,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark BrowserOxide on jobili target pages.")
    parser.add_argument("--rounds", type=int, default=1, help="Number of rounds per target.")
    parser.add_argument(
        "--target",
        action="append",
        type=_parse_target,
        help="Custom target as name|url|optional_expected_regex|optional_operation. Repeatable.",
    )
    parser.add_argument(
        "--provider-smoke",
        action="store_true",
        help="Also run provider-level search smoke tests through BrowserOxide.",
    )
    parser.add_argument(
        "--provider-smoke-only",
        action="store_true",
        help="Run only provider-level smoke checks and skip generic browser targets.",
    )
    parser.add_argument(
        "--max-provider-ms",
        type=float,
        default=2000.0,
        help="Fail when any provider smoke operation exceeds this duration.",
    )
    parser.add_argument(
        "--output",
        default=".benchmarks/browser-oxide.json",
        help="Path for JSON benchmark report.",
    )
    return parser.parse_args()


async def async_main() -> int:
    args = parse_args()
    targets = args.target or list(DEFAULT_TARGETS)
    rounds = max(args.rounds, 1)

    samples = [] if args.provider_smoke_only else await run_benchmark(targets=targets, rounds=rounds)
    provider_smoke = await run_provider_smoke() if args.provider_smoke or args.provider_smoke_only else []
    report = {
        "created_at": datetime.now(UTC).isoformat(),
        "engine": "browser_oxide",
        "rounds": rounds,
        "targets": [asdict(target) for target in targets],
        "summary": summarize(samples),
        "provider_smoke": [asdict(sample) for sample in provider_smoke],
    }

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nWrote benchmark report: {output_path}")
    print(json.dumps(report["summary"], indent=2, sort_keys=True))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(async_main()))


if __name__ == "__main__":
    main()
