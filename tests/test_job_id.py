from __future__ import annotations

import pytest

from jobili.job_id import JOB_ID_PATTERN, make_job_id


def test_creates_opaque_provider_neutral_ids():
    job_id = make_job_id("jobbank", "49615014")
    assert JOB_ID_PATTERN.match(job_id)
    assert "jobbank" not in job_id
    assert "49615014" not in job_id


def test_ids_are_stable_for_same_provider_and_slug():
    assert make_job_id("jobbank", "49615014") == make_job_id("jobbank", "49615014")


def test_ids_differ_for_different_providers_same_slug():
    assert make_job_id("jobbank", "same") != make_job_id("eluta", "same")


def test_id_pattern():
    assert JOB_ID_PATTERN.match("j_abc123DEF_-ghijklmnopq")
    assert not JOB_ID_PATTERN.match("invalid-id")
    assert not JOB_ID_PATTERN.match("j_short")
    assert not JOB_ID_PATTERN.match("plaintext")


def test_secret_rotation_changes_ids():
    from jobili.config import settings

    original = settings.jobili_job_id_secret
    try:
        settings.jobili_job_id_secret = "first-secret"
        first = make_job_id("jobbank", "49615014")
        settings.jobili_job_id_secret = "second-secret"
        second = make_job_id("jobbank", "49615014")
        assert first != second
    finally:
        settings.jobili_job_id_secret = original


def test_invalid_production_secret_cannot_generate_job_id() -> None:
    from jobili.config import settings

    original_env = settings.jobili_env
    original_secret = settings.jobili_job_id_secret
    try:
        settings.jobili_env = "production"
        settings.jobili_job_id_secret = "short"

        with pytest.raises(ValueError, match="JOBILI_JOB_ID_SECRET"):
            make_job_id("jobbank", "49615014")
    finally:
        settings.jobili_env = original_env
        settings.jobili_job_id_secret = original_secret
