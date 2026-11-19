from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Resolution:
    value: Any
    variant: str | None = None
    reason: str = ""
    error_code: str = ""
    error_message: str = ""
    metadata: dict[str, bool | str | int | float] = field(default_factory=dict)


def error_resolution(default_value: Any, code: str, message: str) -> Resolution:
    return Resolution(
        value=default_value,
        reason="ERROR",
        error_code=code,
        error_message=message,
    )
