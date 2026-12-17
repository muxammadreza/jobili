from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import suppress
from importlib import resources
from pathlib import Path
from typing import Protocol

import yaml

from jobili.config import settings

_PACKAGED_PROFILE = ("profiles", "chrome_148_macos.yaml")


class NativeProfileType(Protocol):
    @staticmethod
    def from_file(path: str) -> object: ...


class BrowserProfileMaterializer:
    """Materialize an ordinary BrowserOxide profile file with one route overlay."""

    def profile_identity(self) -> str:
        profile = self._load_mapping(settings.jobili_browser_oxide_profile_file)
        profile.pop("proxy", None)
        payload = yaml.safe_dump(
            profile, sort_keys=True, allow_unicode=True
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def load_native_profile(
        self,
        profile_type: NativeProfileType,
        proxy_url: str | None,
    ) -> object:
        source_path = settings.jobili_browser_oxide_profile_file
        suffix = Path(source_path).suffix.lower() if source_path else ".yaml"
        if suffix not in {".json", ".yaml", ".yml"}:
            suffix = ".yaml"

        profile = self._load_mapping(source_path)
        if proxy_url is None:
            profile.pop("proxy", None)
        else:
            profile["proxy"] = proxy_url

        temp_path = self._write_private_temp(profile, suffix=suffix)
        try:
            return profile_type.from_file(str(temp_path))
        except Exception:
            raise ValueError("BrowserOxide rejected the materialized profile") from None
        finally:
            temp_path.unlink(missing_ok=True)

    @staticmethod
    def _load_mapping(source_path: str | None) -> dict[str, object]:
        try:
            if source_path:
                path = Path(source_path)
                text = path.read_text(encoding="utf-8")
                value = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
            else:
                text = (
                    resources.files("jobili.browser")
                    .joinpath(*_PACKAGED_PROFILE)
                    .read_text(encoding="utf-8")
                )
                value = yaml.safe_load(text)
        except (OSError, UnicodeError, json.JSONDecodeError, yaml.YAMLError):
            raise ValueError("BrowserOxide base profile could not be loaded") from None

        if not isinstance(value, dict):
            raise ValueError("BrowserOxide base profile must contain a top-level mapping")
        return dict(value)

    @staticmethod
    def _write_private_temp(profile: dict[str, object], *, suffix: str) -> Path:
        fd, raw_path = tempfile.mkstemp(prefix="jobili-browseroxide-", suffix=suffix)
        path = Path(raw_path)
        try:
            os.chmod(path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                if suffix == ".json":
                    json.dump(profile, stream, ensure_ascii=False, separators=(",", ":"))
                else:
                    yaml.safe_dump(profile, stream, sort_keys=False, allow_unicode=True)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            path.unlink(missing_ok=True)
            raise
        return path
