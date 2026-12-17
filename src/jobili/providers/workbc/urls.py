from __future__ import annotations

from urllib.parse import urlencode

from .constants import JOB_DETAIL_URL, PUBLIC_DETAIL_URL


def build_public_detail_url(job_id: str) -> str:
    return PUBLIC_DETAIL_URL.format(job_id=job_id)


def build_detail_api_url(job_id: str, *, language: str = "en", is_toggle: bool = False) -> str:
    query = urlencode(
        {
            "jobId": job_id,
            "language": language,
            "isToggle": str(is_toggle).lower(),
        }
    )
    return f"{JOB_DETAIL_URL}?{query}"
