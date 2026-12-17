"""Makefile contract tests for the direct source-run developer surface."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
MAKEFILE = PROJECT_ROOT / "Makefile"
PYPROJECT = PROJECT_ROOT / "pyproject.toml"

PUBLIC_TARGETS = [
    "help",
    "tools",
    "sync",
    "run",
    "dev",
    "lint",
    "typecheck",
    "test",
    "quality",
    "benchmark",
    "provider-benchmark",
]


def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        **kwargs,
    )


class TestMakeHelp:
    def test_make_help_exits_zero(self) -> None:
        result = run(["make", "help"])
        assert result.returncode == 0, f"make help failed:\n{result.stderr}"

    def test_make_default_is_help(self) -> None:
        result = run(["make"])
        assert result.returncode == 0
        assert "help" in result.stdout + result.stderr

    def test_help_lists_all_public_targets(self) -> None:
        result = run(["make", "help"])
        output = result.stdout + result.stderr
        missing = [target for target in PUBLIC_TARGETS if target not in output]
        assert not missing, f"Targets missing from `make help`: {missing}"


class TestMakeDryRun:
    @pytest.mark.parametrize(
        "target",
        ["tools", "sync", "run", "dev", "lint", "typecheck", "test", "quality", "benchmark", "provider-benchmark"],
    )
    def test_dry_run_exits_zero(self, target: str) -> None:
        result = run(["make", "-n", target])
        assert result.returncode == 0, (
            f"`make -n {target}` failed (exit {result.returncode}):\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )


class TestMakefileText:
    def test_makefile_exists(self) -> None:
        assert MAKEFILE.exists()

    def _makefile_text(self) -> str:
        return MAKEFILE.read_text()

    def test_quality_delegates_to_uv(self) -> None:
        text = self._makefile_text()
        assert "uv run ruff" in text
        assert "uv run mypy" in text
        assert "uv run pytest" in text

    def test_sync_builds_python_dependencies_from_lockfile(self) -> None:
        text = self._makefile_text()
        assert "uv sync --locked" in text
        assert "cargo build" not in text

    def test_browseroxide_uses_checked_in_local_override(self) -> None:
        config = tomllib.loads(PYPROJECT.read_text())
        source = config["tool"]["uv"]["sources"]["browser-oxide"]
        assert source == {"path": "third_party/browser_oxide"}

        revision = (PROJECT_ROOT / "third_party/browser_oxide/JOBILI_UPSTREAM_REVISION").read_text().strip()
        assert revision == "9cd4af36b744bc8f9047bcceeb341610a6f32109"

    def test_run_and_dev_use_python_runtime_directly(self) -> None:
        text = self._makefile_text()
        assert "uv run jobili" in text
        assert "jobili-browser-oxide-engine" not in text

    def test_no_docker_compose_or_ops_targets_remain(self) -> None:
        text = self._makefile_text().lower()
        for removed in (
            "docker compose",
            "docker build",
            "compose.yaml",
            "backup:",
            "deploy:",
            "rollback:",
            "container-smoke",
        ):
            assert removed not in text

    def test_phony_includes_all_public_targets(self) -> None:
        text = self._makefile_text()
        phony_match = re.search(r"\.PHONY\s*:(.*?)(?=\n[^\s]|\Z)", text, re.DOTALL)
        assert phony_match is not None
        phony_list = phony_match.group(1)
        missing = [target for target in PUBLIC_TARGETS if target not in phony_list]
        assert not missing, f"Targets not listed in .PHONY: {missing}"
