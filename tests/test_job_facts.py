from __future__ import annotations

from jobili.job_facts import (
    EmploymentType,
    FactAuthority,
    FactCandidate,
    WorkArrangement,
    normalize_employment_term,
    normalize_employment_types,
    normalize_work_arrangement,
    reconcile_candidates,
)


def test_normalize_employment_types_preserves_multiple_explicit_values() -> None:
    assert normalize_employment_types("Full Time or Part Time") == [EmploymentType.FULL_TIME, EmploymentType.PART_TIME]


def test_normalize_employment_types_handles_provider_term_without_workplace_leakage() -> None:
    assert normalize_employment_types("Permanent employment Full time") == [EmploymentType.FULL_TIME]
    assert normalize_employment_types("On site") == []


def test_normalize_employment_types_does_not_equate_casual_with_per_diem() -> None:
    assert normalize_employment_types("Casual") == [EmploymentType.OTHER]
    assert normalize_employment_types("Per diem") == [EmploymentType.PER_DIEM]


def test_normalize_employment_term_extracts_explicit_term_without_type() -> None:
    assert normalize_employment_term("Permanent employment Full time") == "Permanent"
    assert normalize_employment_term("Temporary employment Part time") == "Temporary"
    assert normalize_employment_term("Full time") is None


def test_normalize_work_arrangement_is_separate_from_employment_type() -> None:
    assert normalize_work_arrangement("On-site only") is WorkArrangement.ONSITE
    assert normalize_work_arrangement("Hybrid work") is WorkArrangement.HYBRID
    assert normalize_work_arrangement("Virtual job") is WorkArrangement.REMOTE
    assert normalize_work_arrangement("Full-time") is None


def test_reconcile_candidates_prefers_higher_authority() -> None:
    result = reconcile_candidates(
        [
            FactCandidate(value=[EmploymentType.FULL_TIME], authority=FactAuthority.PROVIDER_HEADER, source="eluta-tag"),
            FactCandidate(
                value=[EmploymentType.PART_TIME],
                authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                source="employer-description:job type",
            ),
        ]
    )

    assert result.value == [EmploymentType.PART_TIME]
    assert result.authority is FactAuthority.EMPLOYER_LABELED_CONTENT
    assert result.conflict is False


def test_reconcile_candidates_clears_equal_authority_conflict() -> None:
    result = reconcile_candidates(
        [
            FactCandidate(
                value=[EmploymentType.FULL_TIME],
                authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                source="description-a",
            ),
            FactCandidate(
                value=[EmploymentType.PART_TIME],
                authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                source="description-b",
            ),
        ]
    )

    assert result.value is None
    assert result.authority is FactAuthority.EMPLOYER_LABELED_CONTENT
    assert result.conflict is True
    assert set(result.sources) == {"description-a", "description-b"}
