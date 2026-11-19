from __future__ import annotations

import json
from typing import Any

from .validator import MAX_JSON_NODES, validate_json_value


def loads(payload: bytes | str) -> Any:
    text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    _reject_deep_nesting(text)
    value = json.loads(
        text,
        parse_constant=_reject_constant,
        object_pairs_hook=_object_without_duplicates,
    )
    _validate_unicode(value)
    return value


def _reject_deep_nesting(payload: str) -> None:
    depth = 0
    quoted = False
    escaped = False
    for character in payload:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
            continue
        if character == '"':
            quoted = True
        elif character in "[{":
            depth += 1
            if depth > 128:
                raise ValueError("JSON nesting exceeds depth 128")
        elif character in "]}":
            depth -= 1


def _validate_unicode(value: Any) -> None:
    _validate_unicode_at(value, [MAX_JSON_NODES])


def _validate_unicode_at(value: Any, remaining: list[int]) -> None:
    if remaining[0] == 0:
        raise ValueError(f"JSON exceeds node budget {MAX_JSON_NODES}")
    remaining[0] -= 1
    if isinstance(value, str):
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise ValueError("JSON string contains an unpaired Unicode surrogate")
        return
    if isinstance(value, list):
        for item in value:
            _validate_unicode_at(item, remaining)
    elif isinstance(value, dict):
        for key, item in value.items():
            if any(0xD800 <= ord(character) <= 0xDFFF for character in key):
                raise ValueError("JSON string contains an unpaired Unicode surrogate")
            _validate_unicode_at(item, remaining)


def dumps(value: Any) -> bytes:
    validate_json_value(value, "JSON")
    return json.dumps(
        value,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key {key!r}")
        result[key] = value
    return result
