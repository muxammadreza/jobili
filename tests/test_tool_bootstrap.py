"""Contract tests for the pinned source-policy tool bootstrap."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import tarfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
TOOL_VERSIONS_ENV = PROJECT_ROOT / "scripts" / "tool-versions.env"
BOOTSTRAP_SCRIPT = PROJECT_ROOT / "scripts" / "bootstrap-tools.sh"
EXPECTED_VERSIONS = {
    "ACTIONLINT_VERSION": "v1.7.12",
    "SHELLCHECK_VERSION": "v0.11.0",
}


def parse_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            result[key.strip()] = value.strip()
    return result


def run_bootstrap(
    *,
    tools_dir: Path,
    extra_env: dict[str, str] | None = None,
    timeout: int = 20,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "TOOLS_DIR": str(tools_dir)}
    env.update(extra_env or {})
    return subprocess.run(
        ["sh", str(BOOTSTRAP_SCRIPT)],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_version_file_contains_only_current_tools() -> None:
    assert parse_env_file(TOOL_VERSIONS_ENV) == EXPECTED_VERSIONS


def test_bootstrap_is_executable_posix_shell() -> None:
    assert BOOTSTRAP_SCRIPT.stat().st_mode & stat.S_IXUSR
    assert BOOTSTRAP_SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/bin/sh"


def test_bootstrap_keeps_checksum_and_testability_contracts() -> None:
    content = BOOTSTRAP_SCRIPT.read_text(encoding="utf-8")
    for term in ("tool-versions.env", "TOOLS_BASE_URL", "TOOLS_DIR", "verify_sha256", "Checksum mismatch"):
        assert term in content
    assert "trivy" not in content.casefold()
    assert "age-keygen" not in content.casefold()


def test_unknown_os_is_rejected(tmp_path: Path) -> None:
    result = run_bootstrap(tools_dir=tmp_path / "bin", extra_env={"TOOLS_OS": "plan9"})
    assert result.returncode != 0
    assert "Unsupported OS: plan9" in result.stderr


def test_unknown_architecture_is_rejected(tmp_path: Path) -> None:
    result = run_bootstrap(tools_dir=tmp_path / "bin", extra_env={"TOOLS_ARCH": "sparc64"})
    assert result.returncode != 0
    assert "Unsupported architecture: sparc64" in result.stderr


def test_corrupt_actionlint_archive_is_rejected_before_install(tmp_path: Path) -> None:
    fixture = (
        tmp_path
        / "fixtures"
        / "rhysd"
        / "actionlint"
        / "releases"
        / "download"
        / "v1.7.12"
    )
    fixture.mkdir(parents=True)
    archive = fixture / "actionlint_1.7.12_linux_amd64.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"not the pinned actionlint binary"
        info = tarfile.TarInfo("actionlint")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    result = run_bootstrap(
        tools_dir=tmp_path / "bin",
        extra_env={
            "TOOLS_BASE_URL": (tmp_path / "fixtures").as_uri(),
            "TOOLS_OS": "linux",
            "TOOLS_ARCH": "amd64",
        },
    )

    assert result.returncode != 0
    assert "Checksum mismatch" in result.stderr
    assert not (tmp_path / "bin" / "actionlint").exists()


def test_existing_exact_versions_skip_network(tmp_path: Path) -> None:
    tools_dir = tmp_path / "bin"
    tools_dir.mkdir()
    actionlint = tools_dir / "actionlint"
    actionlint.write_text("#!/bin/sh\necho 'actionlint 1.7.12'\n", encoding="utf-8")
    actionlint.chmod(0o755)
    shellcheck = tools_dir / "shellcheck"
    shellcheck.write_text("#!/bin/sh\necho 'version: 0.11.0'\n", encoding="utf-8")
    shellcheck.chmod(0o755)

    result = run_bootstrap(
        tools_dir=tools_dir,
        extra_env={"TOOLS_BASE_URL": "http://127.0.0.1:1"},
    )

    assert result.returncode == 0, result.stderr
    assert "skip" in (result.stdout + result.stderr).casefold()


def test_similar_but_unpinned_actionlint_version_is_not_accepted(tmp_path: Path) -> None:
    tools_dir = tmp_path / "bin"
    tools_dir.mkdir()
    actionlint = tools_dir / "actionlint"
    actionlint.write_text("#!/bin/sh\necho 'actionlint 1.7.120'\n", encoding="utf-8")
    actionlint.chmod(0o755)

    result = run_bootstrap(
        tools_dir=tools_dir,
        extra_env={
            "TOOLS_BASE_URL": "http://127.0.0.1:1",
            "TOOLS_OS": "linux",
            "TOOLS_ARCH": "amd64",
        },
    )

    assert result.returncode != 0
    assert "actionlint_1.7.12_linux_amd64.tar.gz" in result.stderr
