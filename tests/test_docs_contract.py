"""Contracts for current Jobili runtime documentation."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
CURRENT_DOCS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "docs" / "BROWSER_OXIDE_ENGINE.md",
    REPO_ROOT / "docs" / "operations" / "runtime.md",
    REPO_ROOT / "docs" / "operations" / "incidents.md",
)


def test_current_runtime_docs_exist() -> None:
    assert all(path.is_file() for path in CURRENT_DOCS)


@pytest.mark.parametrize("doc_path", CURRENT_DOCS)
def test_current_runtime_docs_do_not_describe_removed_architecture(doc_path: Path) -> None:
    content = doc_path.read_text(encoding="utf-8").casefold()
    forbidden = (
        "docker compose",
        "dockerfile",
        "database_url",
        "postgresql",
        "psycopg",
        "sqlalchemy",
        "alembic",
        "jobili_browser_oxide_engine_processes",
        "warm_full",
        "cold_full",
        "appruntime",
        "lifespantaskspawner",
    )
    assert not any(term in content for term in forbidden)


def test_readme_documents_local_runtime_contract() -> None:
    content = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for term in (
        "async-tinydb",
        "JOBILI_DATA_PATH",
        "JOBILI_JOB_RETENTION_DAYS=5",
        "JOBILI_BROWSER_OXIDE_CONCURRENCY=16",
        "JOBILI_ELUTA_ENABLED=true",
        "JOBILI_JOBBANK_ENABLED=true",
        "JOBILI_WORKBC_ENABLED=true",
        "/health/ready",
        "make run",
        "make quality",
    ):
        assert term in content


def test_browser_documentation_matches_native_python_contract() -> None:
    content = (REPO_ROOT / "docs" / "BROWSER_OXIDE_ENGINE.md").read_text(encoding="utf-8")
    for term in (
        "browser-oxide",
        "Profile.from_file",
        "Browser.navigate()",
        "cold",
        "JOBILI_BROWSER_OXIDE_CONCURRENCY=16",
        "anyio.to_thread.run_sync",
        "BROWSER_OXIDE_NO_SHARED_SESSION=1",
        "CARGO_PROFILE_RELEASE_STRIP=none",
        "curl_cffi",
    ):
        assert term in content
    for removed in ("jobili-browser-oxide-engine", "BrowserEnginePool", "target/release"):
        assert removed not in content


def test_runtime_runbook_documents_store_and_readiness() -> None:
    content = (REPO_ROOT / "docs" / "operations" / "runtime.md").read_text(encoding="utf-8")
    for term in (
        "/health/live",
        "/health/ready",
        "JOBILI_DATA_PATH",
        "single process",
        "five days",
        "native BrowserOxide",
        "asyncio.TaskGroup",
        "ApplicationTaskSpawner",
        "JobiliRuntime",
        "combine_lifespans",
    ):
        assert term in content


@pytest.mark.parametrize("doc_path", CURRENT_DOCS)
def test_internal_links_resolve(doc_path: Path) -> None:
    content = doc_path.read_text(encoding="utf-8")
    for _text, link_url in re.findall(r"\[([^\]]+)\]\(([^)]+)\)", content):
        if link_url.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target = link_url.split("#", 1)[0]
        resolved = (doc_path.parent / target).resolve()
        assert resolved.exists(), f"{doc_path.relative_to(REPO_ROOT)}: broken link {link_url!r}"
