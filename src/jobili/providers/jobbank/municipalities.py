from __future__ import annotations

from parsel import Selector

from jobili.extractors.html import absolute_url, visible_text
from jobili.geo import normalize_lookup_name
from jobili.text import normalize_text

from .constants import BASE_URL, COMPACT_JOB_COUNT_CITY_RE, FMID_RE, JOB_COUNT_CITY_RE
from .models import JobBankMunicipalityRecord


def parse_municipalities(html: str, province_code: str) -> list[JobBankMunicipalityRecord]:
    selector = Selector(text=html)
    records: dict[int, JobBankMunicipalityRecord] = {}
    for link in selector.css('main a[href*="fmid="]'):
        href = link.attrib.get("href", "")
        id_match = FMID_RE.search(href)
        if not id_match:
            continue
        text = visible_text(link)
        city_match = JOB_COUNT_CITY_RE.search(text) or COMPACT_JOB_COUNT_CITY_RE.fullmatch(text)
        if city_match:
            job_count = int(city_match.group("count").replace(",", ""))
            name = normalize_text(city_match.group("city"))
        else:
            job_count = None
            name = normalize_text(text)
        if not name:
            continue
        municipality_id = int(id_match.group(1))
        records[municipality_id] = JobBankMunicipalityRecord(
            municipality_id=municipality_id,
            province_code=province_code,
            name=name,
            normalized_name=normalize_lookup_name(name),
            job_count=job_count,
            source_url=absolute_url(BASE_URL, href),
        )
    return list(records.values())
