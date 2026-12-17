from __future__ import annotations

from jobili.cache_identity import detail_cache_identity_from_urls


def test_detail_cache_identity_canonicalizes_urls_without_dropping_query() -> None:
    identity = detail_cache_identity_from_urls(
        provider_id="eluta",
        provider_job_id="abc",
        posting_url="HTTPS://www.eluta.ca/spl/job?imo=4#section",
        final_apply_url="https://ATS.example.test/apply?id=7#top",
    )

    assert identity is not None
    assert identity.provider_id == "eluta"
    assert identity.provider_job_id == "abc"
    assert identity.posting_url == "https://www.eluta.ca/spl/job?imo=4"
    assert identity.final_apply_url == "https://ats.example.test/apply?id=7#top"


def test_detail_cache_identity_accepts_non_http_absolute_final_apply_url() -> None:
    identity = detail_cache_identity_from_urls(
        provider_id="workbc",
        provider_job_id="abc",
        posting_url="https://jobs.example.test/posting/abc",
        final_apply_url="mailto:jobs@example.test#ignored",
    )

    assert identity is not None
    assert identity.final_apply_url == "mailto:jobs@example.test"


def test_detail_cache_identity_fails_closed_without_required_urls() -> None:
    assert (
        detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="abc",
            posting_url="/relative",
            final_apply_url=None,
        )
        is None
    )
    assert (
        detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="abc",
            posting_url="https://www.eluta.ca/spl/job",
            final_apply_url="/relative-apply",
        )
        is None
    )
