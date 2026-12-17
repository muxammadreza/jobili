from __future__ import annotations

import warnings
from collections.abc import Mapping
from typing import Any

import extruct  # type: ignore[import-untyped]


def extract_job_postings(html: str, *, base_url: str | None = None) -> list[dict[str, Any]]:
    """Extract Schema.org JobPosting objects from supported embedded structured-data syntaxes."""
    with warnings.catch_warnings(record=False):
        warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"pyRdfa(?:\.|$)")
        extracted = extruct.extract(
            html,
            base_url=base_url,
            syntaxes=["json-ld", "microdata", "rdfa"],
            errors="ignore",
            uniform=True,
        )

    postings: list[dict[str, Any]] = []
    for syntax in ("json-ld", "microdata", "rdfa"):
        for item in extracted.get(syntax, []):
            postings.extend(_job_postings_from_item(item))
    return postings


def _job_postings_from_item(item: object) -> list[dict[str, Any]]:
    if not isinstance(item, Mapping):
        return []

    postings: list[dict[str, Any]] = []
    graph = item.get("@graph")
    if isinstance(graph, list):
        for nested in graph:
            postings.extend(_job_postings_from_item(nested))

    if _type_matches(item.get("@type"), "JobPosting"):
        postings.append(dict(item))
    return postings


def _type_matches(raw_type: object, wanted: str) -> bool:
    wanted_casefold = wanted.casefold()
    if isinstance(raw_type, str):
        return raw_type.rsplit("/", 1)[-1].casefold() == wanted_casefold
    if isinstance(raw_type, list):
        return any(_type_matches(item, wanted) for item in raw_type)
    return False
