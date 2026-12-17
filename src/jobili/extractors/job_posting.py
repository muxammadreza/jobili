from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict

from jobili.job_facts import CanonicalJobFacts, Compensation, normalize_employment_types, normalize_work_arrangement
from jobili.text import normalize_text


class _QuantitativeValue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    minValue: Decimal | None = None
    maxValue: Decimal | None = None
    value: Decimal | None = None
    unitText: str | None = None


class _MonetaryAmount(BaseModel):
    model_config = ConfigDict(extra="ignore")

    currency: str | None = None
    value: _QuantitativeValue | Decimal | str | None = None


def job_posting_facts(posting: Mapping[str, Any]) -> CanonicalJobFacts:
    employment_types = []
    raw_employment = posting.get("employmentType")
    employment_values = raw_employment if isinstance(raw_employment, list) else [raw_employment]
    for raw_value in employment_values:
        if not isinstance(raw_value, str):
            continue
        for employment_type in normalize_employment_types(raw_value):
            if employment_type not in employment_types:
                employment_types.append(employment_type)

    work_arrangement = None
    raw_location_type = posting.get("jobLocationType")
    location_values = raw_location_type if isinstance(raw_location_type, list) else [raw_location_type]
    for raw_value in location_values:
        if isinstance(raw_value, str) and (arrangement := normalize_work_arrangement(raw_value)):
            work_arrangement = arrangement
            break

    return CanonicalJobFacts(
        employment_types=employment_types,
        work_arrangement=work_arrangement,
        compensation=_parse_compensation(posting.get("baseSalary")),
    )


def compensation_to_display(compensation: Compensation | None) -> str | None:
    if compensation is None:
        return None
    if compensation.raw_text:
        return normalize_text(compensation.raw_text) or None

    amount = _amount_display(compensation)
    if not amount:
        return None

    parts = [compensation.currency.upper() if compensation.currency else None, amount, _unit_display(compensation.unit)]
    return " ".join(part for part in parts if part) or None


def _parse_compensation(value: object) -> Compensation | None:
    if isinstance(value, str):
        raw = normalize_text(value)
        return Compensation(raw_text=raw) if raw else None
    if not isinstance(value, Mapping):
        return None

    try:
        monetary = _MonetaryAmount.model_validate(dict(value))
    except (ValueError, TypeError):
        return None

    if isinstance(monetary.value, _QuantitativeValue):
        quantitative = monetary.value
        minimum = quantitative.minValue if quantitative.minValue is not None else quantitative.value
        maximum = quantitative.maxValue if quantitative.maxValue is not None else quantitative.value
        return Compensation(
            min_amount=minimum,
            max_amount=maximum,
            currency=_clean_currency(monetary.currency),
            unit=normalize_text(quantitative.unitText).upper() or None,
        )

    scalar = _decimal_value(monetary.value)
    if scalar is None:
        return None
    return Compensation(
        min_amount=scalar,
        max_amount=scalar,
        currency=_clean_currency(monetary.currency),
    )


def _amount_display(compensation: Compensation) -> str | None:
    minimum = _decimal_display(compensation.min_amount)
    maximum = _decimal_display(compensation.max_amount)
    if minimum and maximum and minimum != maximum:
        return f"{minimum}–{maximum}"
    return minimum or maximum


def _decimal_display(value: Decimal | None) -> str | None:
    if value is None:
        return None
    normalized = format(value, "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized or "0"


def _unit_display(value: str | None) -> str | None:
    unit = normalize_text(value).upper()
    return {
        "HOUR": "per hour",
        "DAY": "per day",
        "WEEK": "per week",
        "MONTH": "per month",
        "YEAR": "per year",
    }.get(unit, unit.casefold() if unit else None)


def _clean_currency(value: str | None) -> str | None:
    currency = normalize_text(value).upper()
    return currency or None


def _decimal_value(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
