from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from jobili.config import settings
from jobili.log_setup import configure_logging


@pytest.fixture(autouse=True)
def restore_root_logging() -> Iterator[None]:
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    original_level = root.level
    dependency_levels = {
        name: logging.getLogger(name).level for name in ("asyncio", "httpcore", "httpx")
    }
    yield
    root.handlers[:] = original_handlers
    root.setLevel(original_level)
    for name, level in dependency_levels.items():
        logging.getLogger(name).setLevel(level)


def test_text_logging_preserves_shape_without_duplicate_handlers(
    monkeypatch,
    capsys,
) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "text")
    monkeypatch.setattr(settings, "jobili_log_level", "INFO")

    # When
    configure_logging()
    configure_logging()
    logging.getLogger("jobili.test").info("ready", extra={"request_id": "baseline-1"})

    # Then
    lines = capsys.readouterr().err.splitlines()
    assert len(logging.getLogger().handlers) == 1
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO \[jobili\.test\] ready "
        r"request_id='baseline-1'",
        lines[-1],
    )


def test_json_logging_emits_stable_shape_and_json_safe_extras(monkeypatch, capsys) -> None:
    # Given
    before = datetime.now(UTC) - timedelta(seconds=1)
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    monkeypatch.setattr(settings, "jobili_log_level", "INFO")

    # When
    configure_logging()
    logging.getLogger("jobili.test").info(
        "ready %s",
        "now",
        extra={"attempt": 2, "request_id": "json-1", "tags": ["one", "two"]},
    )

    # Then
    import json

    record = json.loads(capsys.readouterr().err.splitlines()[-1])
    timestamp = datetime.fromisoformat(record.pop("timestamp"))
    assert before <= timestamp <= datetime.now(UTC) + timedelta(seconds=1)
    assert timestamp.tzinfo is UTC
    assert record == {
        "attempt": 2,
        "level": "info",
        "logger": "jobili.test",
        "message": "ready now",
        "request_id": "json-1",
        "tags": ["one", "two"],
    }


def test_json_logging_redacts_sensitive_keys_and_contains_multiline_values(
    monkeypatch,
    capsys,
) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    sensitive_values = {
        "Authorization": "Bearer auth-value",
        "COOKIE": "session=cookie-value",
        "database_url": "postgresql://user:password@host/db",
        "my_password": "password-value",
        "payload": "first\nsecond",
        "proxy_url": "http://user:proxy-password@proxy:8080",
        "refreshToken": "token-value",
        "secret_key": "secret-value",
    }

    # When
    configure_logging()
    logging.getLogger("jobili.test").info(
        "line one\nline two",
        extra={**sensitive_values, "safe_multiline": "alpha\nbeta\r\ngamma"},
    )

    # Then
    import json

    output = capsys.readouterr().err
    lines = output.splitlines()
    record = json.loads(lines[-1])
    assert len(lines) == 2
    assert record["message"] == "line one\nline two"
    assert record["safe_multiline"] == "alpha\nbeta\r\ngamma"
    assert all(record[key] == "[REDACTED]" for key in sensitive_values)
    assert all(raw not in output for raw in sensitive_values.values())


def test_json_logging_falls_back_to_repr_for_unknown_and_cyclic_extras(
    monkeypatch,
    capsys,
) -> None:
    class UnknownValue:
        def __repr__(self) -> str:
            return "<unknown-value>"

    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    cyclic: list[object] = []
    cyclic.append(cyclic)

    # When
    configure_logging()
    logging.getLogger("jobili.test").info(
        "fallback",
        extra={"cyclic": cyclic, "unknown": UnknownValue()},
    )

    # Then
    import json

    record = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert record["cyclic"] == ["[CYCLE]"]
    assert record["unknown"] == "<unknown-value>"


def test_json_logging_redacts_sensitive_values_inside_cyclic_mappings(
    monkeypatch,
    capsys,
) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    cyclic: dict[str, object] = {"password": "cycle-secret-value", "safe": "visible"}
    cyclic["self"] = cyclic

    # When
    configure_logging()
    logging.getLogger("jobili.test").info("cyclic", extra={"context": cyclic})

    # Then
    import json

    output = capsys.readouterr().err
    record = json.loads(output.splitlines()[-1])
    assert record["context"] == {
        "password": "[REDACTED]",
        "safe": "visible",
        "self": "[CYCLE]",
    }
    assert "cycle-secret-value" not in output


def test_json_logging_serializes_non_string_extra_keys(monkeypatch, capsys) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "json")

    # When
    configure_logging()
    logging.getLogger("jobili.test").info("key", extra={7: "seven"})

    # Then
    import json

    lines = capsys.readouterr().err.splitlines()
    record = json.loads(lines[-1])
    assert len(lines) == 2
    assert record["7"] == "seven"


@pytest.mark.parametrize("tracebacks", [False, True])
def test_json_logging_structures_exceptions_according_to_traceback_policy(
    monkeypatch,
    capsys,
    tracebacks: bool,
) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    monkeypatch.setattr(settings, "jobili_log_tracebacks", tracebacks)

    # When
    configure_logging()
    try:
        raise RuntimeError("failure\nwith control\x00")
    except RuntimeError:
        logging.getLogger("jobili.test").exception("operation failed")

    # Then
    import json

    lines = capsys.readouterr().err.splitlines()
    record = json.loads(lines[-1])
    assert len(lines) == 2
    assert record["exception"]["type"] == "RuntimeError"
    assert record["exception"]["message"] == "failure\nwith control\x00"
    assert ("traceback" in record["exception"]) is tracebacks


def test_reconfiguration_switches_formats_without_duplicate_handlers(
    monkeypatch,
    capsys,
) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "text")
    configure_logging()
    monkeypatch.setattr(settings, "jobili_log_format", "json")
    configure_logging()

    # When
    monkeypatch.setattr(settings, "jobili_log_format", "text")
    configure_logging()
    logging.getLogger("jobili.test").warning("still usable")

    # Then
    lines = capsys.readouterr().err.splitlines()
    assert len(logging.getLogger().handlers) == 1
    assert len(lines) == 4
    assert lines[-1].endswith(" WARNING [jobili.test] still usable")


def test_unknown_log_format_falls_back_to_text(monkeypatch, capsys) -> None:
    # Given
    monkeypatch.setattr(settings, "jobili_log_format", "not-a-format")

    # When
    configure_logging()
    logging.getLogger("jobili.test").info("fallback")

    # Then
    lines = capsys.readouterr().err.splitlines()
    assert lines[-1].endswith(" INFO [jobili.test] fallback")
