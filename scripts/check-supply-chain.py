#!/usr/bin/env python3
"""Source-level supply-chain checks for Jobili.

Validates:
  1. GitHub Actions are pinned to full commit SHAs.
  2. ``uv.lock`` is synchronized with ``pyproject.toml``.

Requires only the Python standard library.
Exit code 0 means all checks pass; 1 means one or more failures.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def check_workflow_shas() -> list[str]:
    """Require every external ``uses:`` reference to use a 40-hex SHA."""
    errors: list[str] = []
    workflow_dir = os.path.join(_REPO_ROOT, ".github", "workflows")
    if not os.path.isdir(workflow_dir):
        return ["Missing .github/workflows directory"]

    for filename in sorted(os.listdir(workflow_dir)):
        if not filename.endswith((".yml", ".yaml")):
            continue
        path = os.path.join(workflow_dir, filename)
        with open(path, encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                match = re.match(r"^\s*uses:\s+(\S+)", line)
                if not match:
                    continue
                full_ref = match.group(1)
                if full_ref.startswith(("./", "docker://")):
                    continue
                if "@" not in full_ref:
                    errors.append(f"{filename}:{lineno}: uses '{full_ref}' missing @ref")
                    continue
                _owner_action, ref = full_ref.rsplit("@", 1)
                if not _COMMIT_SHA_RE.fullmatch(ref):
                    errors.append(
                        f"{filename}:{lineno}: uses tag '{full_ref}' instead of commit SHA"
                    )
    return errors


def check_lockfile_drift() -> list[str]:
    """Ask uv itself whether the lockfile matches project metadata."""
    try:
        completed = subprocess.run(
            ["uv", "lock", "--check"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"Unable to verify uv.lock: {type(exc).__name__}"]

    if completed.returncode == 0:
        return []
    detail = (completed.stderr or completed.stdout).strip().splitlines()
    message = detail[-1] if detail else "uv lock --check failed"
    return [message]


def main() -> int:
    checks = [
        ("Workflow actions pinned to commit SHA", check_workflow_shas()),
        ("uv.lock matches pyproject.toml", check_lockfile_drift()),
    ]
    failures = 0
    for label, errors in checks:
        if errors:
            print(f"  FAIL  {label}")
            for error in errors:
                print(f"        {error}")
            failures += len(errors)
        else:
            print(f"  PASS  {label}")

    print()
    if failures:
        print(f"{failures} supply-chain issue(s) found")
        return 1
    print("All supply-chain checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
