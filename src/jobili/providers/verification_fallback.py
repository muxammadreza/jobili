from __future__ import annotations

USER_VERIFICATION_CATEGORY = "user_verification"


def is_user_verification_error(exc: object) -> bool:
    return getattr(exc, "category", None) == USER_VERIFICATION_CATEGORY
