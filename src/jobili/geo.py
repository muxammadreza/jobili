from __future__ import annotations

import re

from jobili.text import normalize_text

PROVINCE_CODES: set[str] = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
PROVINCE_NAME_TO_CODE = {
    "alberta": "AB",
    "british columbia": "BC",
    "b c": "BC",
    "bc": "BC",
    "manitoba": "MB",
    "new brunswick": "NB",
    "newfoundland": "NL",
    "newfoundland and labrador": "NL",
    "nova scotia": "NS",
    "northwest territories": "NT",
    "nunavut": "NU",
    "ontario": "ON",
    "prince edward island": "PE",
    "quebec": "QC",
    "québec": "QC",
    "saskatchewan": "SK",
    "yukon": "YT",
}
PROVINCE_NAMES = set(PROVINCE_NAME_TO_CODE)
COUNTRYWIDE_LOCATIONS = {"canada", "ca", "anywhere", "all canada", "all of canada", "across canada", "nationwide", "national"}


def normalize_lookup_name(value: str) -> str:
    return " ".join(value.casefold().replace(".", " ").replace("-", " ").split())


def province_code(value: str | None) -> str | None:
    if not value:
        return None
    normalized = normalize_lookup_name(value).strip(",")
    upper = normalized.upper()
    if upper in PROVINCE_CODES:
        return upper
    return PROVINCE_NAME_TO_CODE.get(normalized)


def normalize_canadian_location(value: str | None) -> str:
    text = normalize_text(value)
    if not text:
        return ""
    match = re.fullmatch(r"(.+?)\s+([A-Z]{2})", text)
    if match and match.group(2) in PROVINCE_CODES and not match.group(1).endswith(","):
        return f"{match.group(1)}, {match.group(2)}"
    return text


def clean_location(text: str) -> str:
    text = re.sub(r"\b([A-Z]{2})([A-Z]\d)", r"\1 \2", text)
    text = re.sub(r"(\w)\.([A-Z])", r"\1. \2", text)
    text = re.sub(r"\s*\(([A-Z]{2})\)\s*$", r", \1", text)
    return normalize_text(text)


def split_location(location: str | None) -> tuple[str | None, str | None]:
    if not location:
        return None, None
    value = normalize_text(location).strip(",")
    if not value or value.casefold() in COUNTRYWIDE_LOCATIONS:
        return None, None

    comma_parts = [part.strip() for part in value.split(",") if part.strip()]
    if len(comma_parts) >= 2:
        province = province_code(comma_parts[-1])
        city = ", ".join(comma_parts[:-1]).strip() or None
        return city, province

    province = province_code(value)
    if province:
        return None, province

    space_parts = value.split()
    if space_parts:
        province = province_code(space_parts[-1])
        if province and len(space_parts) > 1:
            return " ".join(space_parts[:-1]), province

    return value, None
