from __future__ import annotations

import json
import logging
import math
import sys
from datetime import UTC, datetime
from typing import Final

from jobili.config import settings

_RESERVED: Final = {
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "module",
    "msecs",
    "message",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "thread",
    "threadName",
    "taskName",
}
_REDACTED: Final = "[REDACTED]"
_CYCLE: Final = "[CYCLE]"
_SENSITIVE_KEY_PARTS: Final = (
    "authorization",
    "cookie",
    "password",
    "secret",
    "token",
    "proxy",
    "url",
    "payload",
)

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]


def _is_sensitive_key(key: str) -> bool:
    normalized = key.casefold()
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _safe_repr(value: object) -> str:
    try:
        return repr(value)
    except Exception:  # Arbitrary logging extras may have broken repr methods.
        return f"<unrepresentable {type(value).__name__}>"


def _safe_key(value: object) -> str:
    try:
        return str(value)
    except Exception:  # Arbitrary logging keys may have broken string conversion.
        return _safe_repr(value)


def _json_safe(value: object) -> JsonValue:
    try:
        return _normalize_json_value(value, set())
    except Exception:  # Arbitrary container subclasses may fail during traversal.
        return f"<unserializable {type(value).__name__}>"


def _normalize_json_value(value: object, active_container_ids: set[int]) -> JsonValue:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _safe_repr(value)

    if isinstance(value, (list, tuple)):
        value_id = id(value)
        if value_id in active_container_ids:
            return _CYCLE
        active_container_ids.add(value_id)
        normalized = [_normalize_json_value(item, active_container_ids) for item in value]
        active_container_ids.remove(value_id)
        return normalized
    if isinstance(value, dict):
        value_id = id(value)
        if value_id in active_container_ids:
            return _CYCLE
        active_container_ids.add(value_id)
        normalized_dict = {
            normalized_key: (
                _REDACTED
                if _is_sensitive_key(normalized_key)
                else _normalize_json_value(item, active_container_ids)
            )
            for normalized_key, item in sorted(
                ((_safe_key(key), item) for key, item in value.items()),
                key=lambda entry: entry[0],
            )
        }
        active_container_ids.remove(value_id)
        return normalized_dict
    return _safe_repr(value)


class ExtraFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras: list[str] = []
        normalized_extras = sorted(
            ((_safe_key(key), value) for key, value in record.__dict__.items()),
            key=lambda entry: entry[0],
        )
        for key, value in normalized_extras:
            if key not in _RESERVED and not key.startswith("_"):
                extras.append(f"{key}={value!r}")
        if extras:
            return f"{base} {' '.join(extras)}"
        return base


class JsonFormatter(logging.Formatter):
    def __init__(self, *, include_tracebacks: bool) -> None:
        super().__init__()
        self._include_tracebacks = include_tracebacks

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds")
        event: dict[str, JsonValue] = {
            "timestamp": timestamp.replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        extras = sorted(
            ((_safe_key(key), value) for key, value in record.__dict__.items()),
            key=lambda entry: entry[0],
        )
        for key, value in extras:
            if key not in _RESERVED and not key.startswith("_"):
                event[key] = _REDACTED if _is_sensitive_key(key) else _json_safe(value)

        if record.exc_info is not None and record.exc_info[1] is not None:
            exception = record.exc_info[1]
            exception_data: dict[str, JsonValue] = {
                "type": type(exception).__name__,
                "message": str(exception),
            }
            if self._include_tracebacks:
                exception_data["traceback"] = self.formatException(record.exc_info)
            event["exception"] = exception_data

        return json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True)


def configure_logging() -> None:
    level = logging.getLevelNamesMapping().get(settings.jobili_log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    if settings.jobili_log_format.casefold() == "json":
        formatter: logging.Formatter = JsonFormatter(
            include_tracebacks=settings.jobili_log_tracebacks,
        )
    else:
        formatter = ExtraFormatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    root.addHandler(handler)

    for logger_name in ("httpcore", "httpx", "asyncio"):
        logging.getLogger(logger_name).setLevel(max(level, logging.WARNING))

    logging.getLogger("jobili").info(
        "logging configured",
        extra={"log_level": logging.getLevelName(level), "log_format": settings.jobili_log_format},
    )
