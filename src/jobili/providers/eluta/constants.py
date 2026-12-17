from __future__ import annotations

import re

ELUTA_BASE_URL = "https://www.eluta.ca"
OPENSEARCH_URL = f"{ELUTA_BASE_URL}/opensearch"
JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")
DETAIL_JOB_ID_RE = re.compile(r"-([a-f0-9]{32})$")
POSTAL_CODE_RE = re.compile(r"^[A-Z]\d[A-Z][ -]?\d[A-Z]\d$", re.IGNORECASE)
