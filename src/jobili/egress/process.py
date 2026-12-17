from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections import deque
from contextlib import suppress
from pathlib import Path

import anyio
from packaging.version import InvalidVersion, Version

from .errors import EgressProcessError

log = logging.getLogger(__name__)

# Helpers run in their own session (so a terminal Ctrl+C reaches jobili first and shutdown stays
# orderly), which also means a SIGKILL of jobili -- or of its process group, as a supervising
# script does after a grace period -- leaves tor/usque/sing-box running with nobody to stop them.
# macOS has no PR_SET_PDEATHSIG, so supervision is explicit: every helper records a pidfile, a
# tiny detached reaper process waits for jobili to exit and stops whatever is still recorded, and
# startup reaps pidfiles left by an owner that is already gone.
_REAPER_SOURCE = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def command_matches(pid, executable):
    try:
        out = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2
        ).stdout.strip()
    except Exception:
        return False
    return bool(out) and os.path.basename(out) == executable


def stop(pid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for kill in (os.killpg, os.kill):
            try:
                kill(pid, sig)
                break
            except (ProcessLookupError, PermissionError):
                continue
        for _ in range(20):
            if not alive(pid):
                return
            time.sleep(0.1)


def reap(pid_dir, owner=None, skip_live_owners=True):
    reaped = 0
    for path in sorted(Path(pid_dir).glob("*.json")):
        try:
            record = json.loads(path.read_text())
            record_owner, pid, executable = int(record["owner"]), int(record["pid"]), str(record["executable"])
        except Exception:
            path.unlink(missing_ok=True)
            continue
        if owner is not None and record_owner != owner:
            continue
        if skip_live_owners and (record_owner == os.getpid() or alive(record_owner)):
            continue
        if alive(pid) and command_matches(pid, executable):
            stop(pid)
            reaped += 1
        path.unlink(missing_ok=True)
    return reaped


if __name__ == "__main__":
    pid_dir, owner = sys.argv[1], int(sys.argv[2])
    while alive(owner):
        time.sleep(0.5)
    reap(pid_dir, owner, skip_live_owners=False)
"""

_reaper_namespace: dict[str, object] = {}
exec(compile(_REAPER_SOURCE, "<jobili-helper-reaper>", "exec"), _reaper_namespace)
_helper_pid_dir: Path | None = None
_reaper_process: subprocess.Popen[bytes] | None = None


def configure_helper_supervision(pid_dir: Path) -> int:
    """Enable helper pidfiles, reap orphans of dead owners, and start the exit reaper.

    Returns the number of orphaned helpers stopped. Idempotent per process.
    """
    global _helper_pid_dir, _reaper_process
    pid_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    reap = _reaper_namespace["reap"]
    assert callable(reap)
    reaped = int(reap(str(pid_dir)))
    if reaped:
        log.warning("egress_orphaned_helpers_reaped", extra={"count": reaped})
    _helper_pid_dir = pid_dir
    if _reaper_process is None or _reaper_process.poll() is not None:
        try:
            script = pid_dir / "jobili-helper-reaper.py"
            script.write_text(_REAPER_SOURCE, encoding="utf-8")
            _reaper_process = subprocess.Popen(
                [sys.executable, "-I", str(script), str(pid_dir), str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            log.warning("egress_helper_reaper_unavailable", exc_info=True)
    return reaped


def _write_helper_pidfile(pid: int | None, argv: tuple[str, ...]) -> Path | None:
    pid_dir = _helper_pid_dir
    if pid_dir is None or pid is None:
        return None
    path = pid_dir / f"{os.getpid()}-{pid}.json"
    try:
        path.write_text(
            json.dumps({"owner": os.getpid(), "pid": pid, "executable": os.path.basename(argv[0])}),
            encoding="utf-8",
        )
    except OSError:
        return None
    return path


async def ensure_tcp_port_available(host: str, port: int, *, source: str) -> None:
    """Fail if a helper cannot exclusively bind its configured TCP listener."""

    try:
        listener = await anyio.create_tcp_listener(local_host=host, local_port=port)
    except OSError as exc:
        raise EgressProcessError(source, f"TCP port {host}:{port} is already in use") from exc
    await listener.aclose()


class HelperOutputFailure(EgressProcessError):
    """The helper printed a terminal failure line while readiness was awaited."""

    def __init__(self, name: str, line: str) -> None:
        super().__init__(name, "helper reported a terminal failure")
        self.line = line


class ManagedHelperProcess:
    """Own one argv-launched helper process and its bounded diagnostic reader."""

    def __init__(
        self,
        name: str,
        argv: tuple[str, ...],
        *,
        shutdown_grace_seconds: float = 0.5,
        diagnostic_lines: int = 20,
    ) -> None:
        if not argv:
            raise ValueError("helper argv cannot be empty")
        self.name = name
        self.argv = argv
        self._shutdown_grace_seconds = shutdown_grace_seconds
        self._diagnostics: deque[str] = deque(maxlen=max(diagnostic_lines, 1))
        self._diagnostic_condition = anyio.Condition()
        self._process: anyio.abc.Process | None = None
        self._output_task: asyncio.Task[None] | None = None
        self._output_closed = False
        self._pidfile: Path | None = None
        self._closed = False

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return tuple(self._diagnostics)

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    async def start(self) -> None:
        if self._process is not None:
            raise EgressProcessError(self.name, "helper is already running")
        creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if os.name == "nt" else 0
        try:
            process = await anyio.open_process(
                self.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            raise EgressProcessError(self.name, "helper failed to start") from exc
        self._process = process
        self._pidfile = _write_helper_pidfile(getattr(process, "pid", None), self.argv)
        if process.stdout is not None:
            self._output_task = asyncio.create_task(
                self._capture_output(process.stdout),
                name=f"helper-output-{self.name}",
            )

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None:
        process = self._require_process()
        try:
            with anyio.fail_after(timeout_seconds):
                while True:
                    if process.returncode is not None:
                        raise EgressProcessError(self.name, "helper exited before readiness")
                    try:
                        stream = await anyio.connect_tcp(host, port)
                    except OSError:
                        await anyio.sleep(0.05)
                        continue
                    await stream.aclose()
                    await anyio.sleep(0)
                    if process.returncode is not None:
                        raise EgressProcessError(self.name, "helper exited during readiness")
                    return
        except TimeoutError as exc:
            raise EgressProcessError(self.name, "helper readiness timed out") from exc

    async def wait_output_contains(
        self,
        text: str,
        *,
        timeout_seconds: float,
        failure_markers: tuple[str, ...] = (),
    ) -> None:
        """Wait for ``text`` in the helper output.

        A line containing one of ``failure_markers`` ends the wait immediately with
        :class:`HelperOutputFailure` (a helper such as sing-box keeps running after a terminal
        tunnel error, so waiting for exit or the timeout would hide the real cause). The wait
        also ends as soon as the helper exits or its output stream closes.
        """
        if not text:
            raise ValueError("output readiness text cannot be empty")
        process = self._require_process()
        folded_markers = tuple(marker.casefold() for marker in failure_markers if marker)

        def matched() -> bool:
            return any(text in line for line in self._diagnostics)

        def failure_line() -> str | None:
            if not folded_markers:
                return None
            for line in self._diagnostics:
                folded = line.casefold()
                if any(marker in folded for marker in folded_markers):
                    return line
            return None

        try:
            with anyio.fail_after(timeout_seconds):
                async with self._diagnostic_condition:
                    while not matched():
                        if (line := failure_line()) is not None:
                            raise HelperOutputFailure(self.name, line)
                        if process.returncode is not None or self._output_closed:
                            raise EgressProcessError(self.name, "helper exited before output readiness")
                        await self._diagnostic_condition.wait()
        except TimeoutError as exc:
            raise EgressProcessError(self.name, "helper output readiness timed out") from exc

    async def wait_exit(self) -> int:
        return await self._require_process().wait()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is not None:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                with anyio.move_on_after(self._shutdown_grace_seconds, shield=True) as scope:
                    await process.wait()
                if scope.cancel_called and process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            else:
                await process.wait()
        if self._pidfile is not None:
            self._pidfile.unlink(missing_ok=True)
            self._pidfile = None
        output_task = self._output_task
        if output_task is not None:
            output_task.cancel()
            await asyncio.gather(output_task, return_exceptions=True)
        self._output_task = None

    async def _capture_output(self, stream: anyio.abc.ByteReceiveStream) -> None:
        pending = b""
        while True:
            try:
                chunk = await stream.receive()
            except anyio.EndOfStream:
                break
            if not chunk:
                break
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                await self._append_diagnostic(line.decode("utf-8", errors="replace")[-4096:])
            if len(pending) > 4096:
                await self._append_diagnostic(pending[-4096:].decode("utf-8", errors="replace"))
                pending = b""
        if pending:
            await self._append_diagnostic(pending.decode("utf-8", errors="replace")[-4096:])
        # EOF means the helper is gone (or closed its output); wake readiness waiters so they
        # report the exit now instead of sleeping until their timeout.
        async with self._diagnostic_condition:
            self._output_closed = True
            self._diagnostic_condition.notify_all()

    async def _append_diagnostic(self, line: str) -> None:
        async with self._diagnostic_condition:
            self._diagnostics.append(line)
            self._diagnostic_condition.notify_all()

    def _require_process(self) -> anyio.abc.Process:
        if self._process is None:
            raise EgressProcessError(self.name, "helper has not started")
        return self._process


def parse_executable_version(output: str, *, prefix: str) -> Version:
    pattern = re.compile(rf"{re.escape(prefix)}\s*:?[\s]+v?([0-9]+(?:\.[0-9]+){{1,3}}(?:[-+._a-zA-Z0-9]*)?)")
    match = pattern.search(output)
    if match is None:
        raise EgressProcessError("version", "unknown executable version output")
    raw = match.group(1).rstrip(".")
    try:
        return Version(raw)
    except InvalidVersion as exc:
        raise EgressProcessError("version", "unsupported executable version output") from exc


async def read_executable_version(
    binary: str,
    *,
    args: tuple[str, ...],
    prefix: str,
    minimum: Version | None = None,
    maximum_exclusive: Version | None = None,
) -> Version:
    try:
        result = await anyio.run_process(
            (binary, *args),
            check=False,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        raise EgressProcessError("version", "version command failed") from exc
    if result.returncode != 0:
        raise EgressProcessError("version", "version command failed")
    output = result.stdout.decode("utf-8", errors="replace")
    version = parse_executable_version(output, prefix=prefix)
    if minimum is not None and version < minimum:
        raise EgressProcessError("version", "executable version is too old")
    if maximum_exclusive is not None and version >= maximum_exclusive:
        raise EgressProcessError("version", "executable major version is unsupported")
    return version
