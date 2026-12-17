"""Startup rollout controls: which engine serves each area, and the route capabilities that follows.

``JOBILI_HTTP_FIRST`` is the master switch; ``JOBILI_ELUTA_RETRIEVAL``, ``JOBILI_JOBBANK_RETRIEVAL`` and
``JOBILI_PAGE_FETCH_RETRIEVAL`` override it per area ("auto" follows it). Read once when the runtime
starts, like provider enablement; changing them needs a restart. WorkBC has no switch: it is an API
provider and never used a browser.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from jobili.config import Settings, settings
from jobili.egress.qualification import ELUTA_FULL_DETAIL, ELUTA_FULL_DETAIL_HTTP, JOBBANK_BROWSER, JOBBANK_HTTP
from jobili.proxy import RouteCapability

RetrievalMode = Literal["http", "browser"]
ElutaSearchSource = Literal["opensearch", "html"]


def _resolve(value: str, *, http_first: bool) -> RetrievalMode:
    if value == "http":
        return "http"
    if value == "browser":
        return "browser"
    return "http" if http_first else "browser"


@dataclass(frozen=True, slots=True)
class RetrievalPlan:
    eluta: RetrievalMode = "http"
    jobbank: RetrievalMode = "http"
    page_fetch: RetrievalMode = "http"
    eluta_search_source: ElutaSearchSource = "opensearch"
    eluta_search_html_fallback: bool = True
    jobbank_browser_fallback: bool = True
    jobbank_browser_fallbacks_per_operation: int = 1

    @classmethod
    def from_settings(cls, values: Settings | None = None) -> RetrievalPlan:
        current = values or settings
        http_first = bool(current.jobili_http_first)
        return cls(
            eluta=_resolve(current.jobili_eluta_retrieval, http_first=http_first),
            jobbank=_resolve(current.jobili_jobbank_retrieval, http_first=http_first),
            page_fetch=_resolve(current.jobili_page_fetch_retrieval, http_first=http_first),
            eluta_search_source=current.jobili_eluta_search_source,
            eluta_search_html_fallback=current.jobili_eluta_search_html_fallback,
            jobbank_browser_fallback=current.jobili_jobbank_browser_fallback,
            jobbank_browser_fallbacks_per_operation=current.jobili_jobbank_browser_fallbacks_per_operation,
        )

    @property
    def eluta_full_detail_capability(self) -> RouteCapability:
        return ELUTA_FULL_DETAIL_HTTP if self.eluta == "http" else ELUTA_FULL_DETAIL

    @property
    def jobbank_capability(self) -> RouteCapability:
        return JOBBANK_HTTP if self.jobbank == "http" else JOBBANK_BROWSER

    @property
    def needs_http_sessions(self) -> bool:
        return "http" in (self.eluta, self.jobbank, self.page_fetch)

    def describe(self) -> dict[str, object]:
        return {
            "eluta": self.eluta,
            "jobbank": self.jobbank,
            "page_fetch": self.page_fetch,
            "workbc": "api",
            "eluta_search_source": self.eluta_search_source,
            "eluta_search_html_fallback": self.eluta_search_html_fallback,
            "jobbank_browser_fallback": self.jobbank_browser_fallback,
        }


def active_plan() -> RetrievalPlan:
    """The plan for the current settings (the runtime keeps the one it started with)."""
    return RetrievalPlan.from_settings(settings)
