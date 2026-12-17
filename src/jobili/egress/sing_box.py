from __future__ import annotations

import hashlib
import io
import os
import platform
import tarfile
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from filelock import AsyncFileLock

SING_BOX_VERSION = "1.14.0-beta.4"
SING_BOX_ARTIFACT_MAX_BYTES = 64 * 1024 * 1024
_RELEASE_BASE_URL = f"https://github.com/SagerNet/sing-box/releases/download/v{SING_BOX_VERSION}"


@dataclass(frozen=True, slots=True)
class SingBoxArtifact:
    filename: str
    sha256: str
    binary_member: str


_ARTIFACTS: dict[tuple[str, str], SingBoxArtifact] = {
    ("darwin", "x86_64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-darwin-amd64.tar.gz",
        sha256="2bd68b5d00af66c8399a8d8571a0660ce500e40163650fa589d9b62c055ba7cc",
        binary_member=f"sing-box-{SING_BOX_VERSION}-darwin-amd64/sing-box",
    ),
    ("darwin", "arm64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-darwin-arm64.tar.gz",
        sha256="32c724cc4dee68a3092038d863b54a17dd0932d227a8fa65c027c62af7d17b4b",
        binary_member=f"sing-box-{SING_BOX_VERSION}-darwin-arm64/sing-box",
    ),
    ("linux", "x86_64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-linux-amd64.tar.gz",
        sha256="f0e77b31af01c3ad2fe8b4cc24d04a30529c38bf500b0fc9ee486367e93c87a8",
        binary_member=f"sing-box-{SING_BOX_VERSION}-linux-amd64/sing-box",
    ),
    ("linux", "arm64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-linux-arm64.tar.gz",
        sha256="a416d38ada6ce81dd4de163b464fe32410b6faf64a8c65a3fc97b855d102c7cc",
        binary_member=f"sing-box-{SING_BOX_VERSION}-linux-arm64/sing-box",
    ),
    ("windows", "x86_64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-windows-amd64.zip",
        sha256="361351090ae3ce6ea7fa8479182311ddb3baa514082cafa78b488cf056c89903",
        binary_member=f"sing-box-{SING_BOX_VERSION}-windows-amd64/sing-box.exe",
    ),
    ("windows", "arm64"): SingBoxArtifact(
        filename=f"sing-box-{SING_BOX_VERSION}-windows-arm64.zip",
        sha256="53e3a47c82a4002aae490f6b8de5e395815cc2eca46335a63345cfa36974dc04",
        binary_member=f"sing-box-{SING_BOX_VERSION}-windows-arm64/sing-box.exe",
    ),
}

Download = Callable[[str], Awaitable[bytes]]


def _normalized_platform() -> tuple[str, str]:
    system = platform.system().lower()
    machine = platform.machine().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "aarch64": "arm64",
    }
    return system, aliases.get(machine, machine)


def _extract_binary(archive: bytes, artifact: SingBoxArtifact) -> bytes:
    if artifact.filename.endswith(".tar.gz"):
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as payload:
            member = payload.getmember(artifact.binary_member)
            if not member.isfile():
                raise RuntimeError("sing-box release member is not a regular file")
            extracted = payload.extractfile(member)
            if extracted is None:
                raise RuntimeError("sing-box release binary could not be extracted")
            return extracted.read()
    if artifact.filename.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive)) as zip_payload, zip_payload.open(artifact.binary_member) as zip_member:
            return zip_member.read()
    raise RuntimeError("unsupported sing-box release archive")


class SingBoxBinaryManager:
    def __init__(
        self,
        *,
        state_dir: Path,
        explicit_binary: str | Path | None = None,
        version: str = SING_BOX_VERSION,
        artifact: SingBoxArtifact | None = None,
        download: Download | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._explicit_binary = Path(explicit_binary) if explicit_binary is not None else None
        self._version = version
        self._download = download
        if artifact is None:
            if version != SING_BOX_VERSION:
                raise ValueError("managed sing-box versions must be pinned in Jobili")
            system, machine = _normalized_platform()
            try:
                artifact = _ARTIFACTS[(system, machine)]
            except KeyError as exc:
                raise RuntimeError(f"unsupported sing-box platform: {system}/{machine}") from exc
        self._artifact = artifact

    async def resolve(self) -> Path:
        if self._explicit_binary is not None:
            return self._explicit_binary

        install_dir = self._state_dir / "bin" / "sing-box" / self._version
        binary_name = "sing-box.exe" if self._artifact.binary_member.endswith(".exe") else "sing-box"
        binary_path = install_dir / binary_name
        lock_path = install_dir.parent / f"{self._version}.lock"
        install_dir.parent.mkdir(parents=True, exist_ok=True)

        lock = AsyncFileLock(lock_path, timeout=60.0)
        async with lock:
            if binary_path.is_file():
                return binary_path

            if self._download is None:
                raise RuntimeError("proxy-routed sing-box download is not configured")
            archive = await self._download(f"{_RELEASE_BASE_URL}/{self._artifact.filename}")
            digest = hashlib.sha256(archive).hexdigest()
            if digest != self._artifact.sha256:
                raise RuntimeError("sing-box release checksum mismatch")
            binary = _extract_binary(archive, self._artifact)

            install_dir.mkdir(parents=True, exist_ok=True)
            temporary = binary_path.with_suffix(binary_path.suffix + ".tmp")
            temporary.write_bytes(binary)
            if os.name != "nt":
                os.chmod(temporary, 0o700)
            os.replace(temporary, binary_path)
            if os.name != "nt":
                os.chmod(binary_path, 0o700)
            return binary_path
