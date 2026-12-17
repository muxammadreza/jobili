from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from jobili.egress.sing_box import SingBoxArtifact, SingBoxBinaryManager


def _tarball(root: str, *, binary: bytes = b"portable-sing-box") -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        info = tarfile.TarInfo(f"{root}/sing-box")
        info.mode = 0o755
        info.size = len(binary)
        archive.addfile(info, io.BytesIO(binary))
    return payload.getvalue()


@pytest.mark.asyncio
async def test_managed_sing_box_downloads_verified_pinned_artifact_once(tmp_path: Path) -> None:
    archive = _tarball("sing-box-test")
    artifact = SingBoxArtifact(
        filename="sing-box-test.tar.gz",
        sha256=hashlib.sha256(archive).hexdigest(),
        binary_member="sing-box-test/sing-box",
    )
    calls = 0

    async def download(_url: str) -> bytes:
        nonlocal calls
        calls += 1
        return archive

    manager = SingBoxBinaryManager(
        state_dir=tmp_path,
        artifact=artifact,
        version="test",
        download=download,
    )

    first = await manager.resolve()
    second = await manager.resolve()

    assert first == second
    assert first.read_bytes() == b"portable-sing-box"
    assert first.stat().st_mode & 0o111
    assert calls == 1


@pytest.mark.asyncio
async def test_managed_sing_box_rejects_checksum_mismatch_without_installing(tmp_path: Path) -> None:
    archive = _tarball("sing-box-test")
    artifact = SingBoxArtifact(
        filename="sing-box-test.tar.gz",
        sha256="0" * 64,
        binary_member="sing-box-test/sing-box",
    )

    async def download(_url: str) -> bytes:
        return archive

    manager = SingBoxBinaryManager(
        state_dir=tmp_path,
        artifact=artifact,
        version="test",
        download=download,
    )

    with pytest.raises(RuntimeError, match="checksum"):
        await manager.resolve()

    assert not (tmp_path / "bin" / "sing-box" / "test" / "sing-box").exists()


@pytest.mark.asyncio
async def test_managed_sing_box_concurrent_resolution_single_flights_across_tasks(tmp_path: Path) -> None:
    archive = _tarball("sing-box-test")
    artifact = SingBoxArtifact(
        filename="sing-box-test.tar.gz",
        sha256=hashlib.sha256(archive).hexdigest(),
        binary_member="sing-box-test/sing-box",
    )
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(_url: str) -> bytes:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return archive

    first = SingBoxBinaryManager(
        state_dir=tmp_path,
        artifact=artifact,
        version="test",
        download=download,
    )
    second = SingBoxBinaryManager(
        state_dir=tmp_path,
        artifact=artifact,
        version="test",
        download=download,
    )

    tasks = [asyncio.create_task(first.resolve()), asyncio.create_task(second.resolve())]
    await asyncio.wait_for(started.wait(), timeout=0.5)
    release.set()
    resolved = await asyncio.gather(*tasks)

    assert resolved[0] == resolved[1]
    assert calls == 1


@pytest.mark.asyncio
async def test_explicit_sing_box_binary_bypasses_managed_download(tmp_path: Path) -> None:
    explicit = tmp_path / "custom-sing-box"
    explicit.write_bytes(b"custom")

    async def download(_url: str) -> bytes:
        raise AssertionError("managed download should not run")

    manager = SingBoxBinaryManager(
        state_dir=tmp_path,
        explicit_binary=explicit,
        download=download,
    )

    assert await manager.resolve() == explicit
