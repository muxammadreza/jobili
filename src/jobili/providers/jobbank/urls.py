from __future__ import annotations

from yarl import URL

from .constants import DEFAULT_CITY_RADIUS_KM, DETAIL_URL, SEARCH_URL
from .models import JobBankSearchParams


def build_search_url(params: JobBankSearchParams) -> str:
    query: dict[str, str] = {
        "searchstring": params.keywords,
        "sort": params.sort,
        "page": str(params.page),
    }
    if params.municipality_id is not None:
        query["mid"] = str(params.municipality_id)
        query["d"] = str(params.radius_km or DEFAULT_CITY_RADIUS_KM)
    elif params.province_code:
        query["fprov"] = params.province_code
    if params.fage is not None:
        query["fage"] = str(params.fage)
    return str(URL(SEARCH_URL).with_query(query))


def build_detail_url(posting_id: str) -> str:
    return DETAIL_URL.format(posting_id=posting_id)
