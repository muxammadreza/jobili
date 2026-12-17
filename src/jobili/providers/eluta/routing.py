from __future__ import annotations

from jobili.config import settings
from jobili.egress.qualification import ELUTA_FULL_DETAIL, ELUTA_FULL_DETAIL_REQUESTS, ELUTA_STATIC
from jobili.proxy import ExitBudget, RouteCapability, RouteRequirement

# ``detail_capability`` is the active full-detail variant: ``ELUTA_FULL_DETAIL`` (BrowserOxide route
# sessions) or ``ELUTA_FULL_DETAIL_HTTP`` (HTTP route sessions), picked by ``RetrievalPlan``. Both
# spend the same per-exit budget, because Eluta counts the same two origin requests.


def build_eluta_search_requirement(*, detail_capability: RouteCapability = ELUTA_FULL_DETAIL) -> RouteRequirement:
    return RouteRequirement(
        consumer_id="eluta-search",
        capability=ELUTA_STATIC,
        preserve_capabilities=(detail_capability,),
    )


def build_eluta_detail_requirement(*, detail_capability: RouteCapability = ELUTA_FULL_DETAIL) -> RouteRequirement:
    return RouteRequirement(
        consumer_id="eluta-detail",
        capability=detail_capability,
        apply_exit_spacing=False,
        max_in_flight_per_exit=1,
        # Eluta does not throttle an exit's request rate: it counts origin requests per exit IP and
        # sends the exit to its reCAPTCHA /sandbox once the count passes its quota, however slowly
        # they arrived. Inside this budget an exit is never gated; once it cannot afford another
        # full detail (Ajax detail + apply redirect) it is retired and replaced.
        exit_budget=ExitBudget(
            requests=settings.jobili_eluta_detail_exit_requests,
            window_seconds=settings.jobili_eluta_detail_exit_window_seconds,
            serving_cost=ELUTA_FULL_DETAIL_REQUESTS,
        ),
    )
