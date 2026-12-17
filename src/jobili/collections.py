from __future__ import annotations

from collections.abc import Callable, Iterable

from jobili.models import JobDetailSection
from jobili.text import normalize_text


def unique_by[T](values: Iterable[T], key: Callable[[T], object]) -> list[T]:
    """Return the first item for each key while preserving input order."""
    seen: set[object] = set()
    results: list[T] = []
    for value in values:
        marker = key(value)
        if marker in seen:
            continue
        seen.add(marker)
        results.append(value)
    return results


def dedupe_strings(values: Iterable[str], *, strip_chars: str = " ;,") -> list[str]:
    """Normalize and case-insensitively dedupe strings while preserving input order."""
    normalized = [normalize_text(value.strip(strip_chars)) for value in values]
    return unique_by((value for value in normalized if value), key=str.casefold)


def dedupe_sections(sections: Iterable[JobDetailSection]) -> list[JobDetailSection]:
    """Dedupe detail sections by heading and case-insensitive content while preserving input order."""
    return unique_by(sections, key=lambda section: (section.heading, section.content.casefold()))
