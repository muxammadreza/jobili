from __future__ import annotations

import base64
import hashlib
import hmac
import re
from typing import TYPE_CHECKING

from jobili.config import settings

if TYPE_CHECKING:
    from jobili.storage.job_aliases import JobAliasRepository

JOB_ID_PATTERN = re.compile(r"^j_[-A-Za-z0-9_]{22}$")


def _get_secret() -> bytes:
    if settings.jobili_env == "production":
        settings.validate_runtime()
    secret = settings.jobili_job_id_secret
    if not secret:
        secret = "dev-insecure-fallback-secret-do-not-use"
    return secret.encode()


def make_job_id(provider_id: str, provider_job_id: str) -> str:
    raw = f"{provider_id}:{provider_job_id}"
    digest = hmac.new(_get_secret(), raw.encode(), hashlib.sha256).digest()
    encoded = base64.urlsafe_b64encode(digest[:16]).rstrip(b"=").decode()
    return f"j_{encoded}"


async def resolve_job_id(opaque_id: str, *, alias_repo: JobAliasRepository) -> tuple[str, str] | None:
    if not JOB_ID_PATTERN.match(opaque_id):
        return None
    alias = await alias_repo.get(opaque_id)
    if alias is None:
        return None
    return alias.provider_id, alias.provider_job_id
