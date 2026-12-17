from __future__ import annotations

import re

BASE_URL = "https://www.jobbank.gc.ca"
SEARCH_URL = f"{BASE_URL}/jobsearch/jobsearch"
DETAIL_URL = f"{BASE_URL}/jobsearch/jobposting/{{posting_id}}"
BROWSE_PROVINCE_URL = f"{BASE_URL}/browsejobs/province/{{province_code}}"
ITEMS_PER_PAGE = 25
DEFAULT_CITY_RADIUS_KM = 25

POSTING_ID_RE = re.compile(r"jobposting/(\d+)")
FMID_RE = re.compile(r"[?&]fmid=(\d+)")
JOB_COUNT_CITY_RE = re.compile(r"(?P<count>[\d,]+)\s+jobs?\s+found\s+in\s+(?P<city>.+)", re.IGNORECASE)
COMPACT_JOB_COUNT_CITY_RE = re.compile(r"(?P<count>[\d,]+)\s+(?P<city>[A-Za-zÀ-ÿ].+)")
JOB_BANK_NUMBER_RE = re.compile(r"Job\s+Bank\s+#\s*(\d+)", re.IGNORECASE)
NOC_RE = re.compile(r"\bNOC\s*(?:Code)?\s*[:#]?\s*(\d{4,5})\b", re.IGNORECASE)

