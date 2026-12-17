from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic.fields import FieldInfo
from pydantic_settings import PydanticBaseSettingsSource

MAX_SECRET_BYTES: Final = 64 * 1024
DEFAULT_SECRETS_DIR: Final = "/run/secrets"
FILE_SECRET_FIELDS: Final = ("jobili_job_id_secret",)


@dataclass(frozen=True, slots=True)
class FileSecretError(Exception):
    field_name: str
    reason: str

    def __str__(self) -> str:
        return f"invalid file secret {self.field_name}: {self.reason}"


def _read_secret_file(directory: Path, field_name: str) -> str | None:
    path = directory / field_name
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise FileSecretError(field_name, "must be a regular non-symlink file") from None

    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise FileSecretError(field_name, "must be a regular non-symlink file")
        if metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise FileSecretError(field_name, "must not be writable by group or other")
        if metadata.st_size > MAX_SECRET_BYTES:
            raise FileSecretError(field_name, "must not exceed 64 KiB")
        chunks: list[bytes] = []
        bytes_read = 0
        while bytes_read <= MAX_SECRET_BYTES:
            chunk = os.read(descriptor, MAX_SECRET_BYTES + 1 - bytes_read)
            if not chunk:
                break
            chunks.append(chunk)
            bytes_read += len(chunk)
    finally:
        os.close(descriptor)

    content = b"".join(chunks)
    if len(content) > MAX_SECRET_BYTES:
        raise FileSecretError(field_name, "must not exceed 64 KiB")
    try:
        value = content.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise FileSecretError(field_name, "must contain UTF-8 text") from None
    if not value:
        raise FileSecretError(field_name, "must not be blank")
    return value


class JobiliFileSecretSettingsSource(PydanticBaseSettingsSource):
    """Load supported file secrets after normal settings sources."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[str | None, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, str]:
        directory = Path(str(self.current_state.get("jobili_secrets_dir", DEFAULT_SECRETS_DIR)))
        values: dict[str, str] = {}
        for field_name in FILE_SECRET_FIELDS:
            if field_name in self.current_state:
                continue
            value = _read_secret_file(directory, field_name)
            if value is not None:
                values[field_name] = value
        return values
