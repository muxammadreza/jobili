from __future__ import annotations

import logging
from collections.abc import Mapping

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)


def validate_persisted[T: BaseModel](model: type[T], row: Mapping[str, object], *, table: str) -> T | None:
    candidate = dict(row)
    if "schema_version" not in candidate:
        candidate["schema_version"] = 1
    try:
        return model.model_validate(candidate)
    except ValidationError as exc:
        log.warning(
            "storage_row_invalid",
            extra={"table": table, "model": model.__name__, "error_count": exc.error_count()},
        )
        return None


def dump_persisted(value: BaseModel) -> dict[str, object]:
    return value.model_dump(mode="json", exclude_none=False)
