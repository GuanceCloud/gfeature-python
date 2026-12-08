from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from .config import Config
from .resolution import Resolution, error_resolution
from .telemetry import Telemetry
from .transport import Transport, parse_json
from .validator import MAX_JSON_NODES, is_number, validate_json_value


class OfrepClient:
    def __init__(self, config: Config, transport: Transport, telemetry: Telemetry):
        self._config = config
        self._transport = transport
        self._telemetry = telemetry

    def check_health(self) -> None:
        error: Exception | None = None
        with self._telemetry.operation("gfeature.center.health_check") as finish:
            try:
                response = self._transport.request_json(
                    "GET", self._config.runtime_url("/healthz")
                )
                if not 200 <= response.status < 300:
                    raise RuntimeError(
                        f"health endpoint returned HTTP {response.status}"
                    )
            except Exception as caught:
                error = caught
                raise
            finally:
                if finish:
                    finish(error)

    def evaluate(
        self, flag_key: str, default_value: Any, context: dict[str, Any]
    ) -> Resolution:
        if not flag_key or flag_key in {".", ".."} or any(c in flag_key for c in "\r\n\x00"):
            return error_resolution(default_value, "FLAG_NOT_FOUND", "invalid flag key")
        endpoint = (
            self._config.runtime_url("/ofrep/v1/evaluate/flags/")
            + f"{quote(flag_key, safe='')}"
        )
        try:
            response = self._transport.request_json(
                "POST", endpoint, {"context": context}
            )
        except Exception as error:
            return error_resolution(default_value, "GENERAL", str(error))
        try:
            result = parse_json(response)
        except ValueError as error:
            if response.status == 404:
                return error_resolution(
                    default_value, "FLAG_NOT_FOUND", "flag was not found"
                )
            return error_resolution(default_value, "PARSE_ERROR", str(error))

        def failure(code: str, message: str) -> Resolution:
            resolution = error_resolution(default_value, code, message)
            metadata = result.get("metadata")
            version = metadata.get("gfeature.flag_version") if isinstance(metadata, dict) else None
            if result.get("key") == flag_key and isinstance(version, str):
                resolution.metadata["gfeature.flag_version"] = version
            return resolution

        try:
            error_code = _error_code(result)
        except ValueError as error:
            return failure("PARSE_ERROR", str(error))
        if not 200 <= response.status < 300 or error_code:
            message = (str(result.get("errorDetails", "")) if 200 <= response.status < 300 else
                       str(result.get("errorDetails") or f"remote evaluation returned HTTP {response.status}"))
            return failure(error_code or "GENERAL", message)
        if result.get("key") != flag_key:
            return failure(
                "PARSE_ERROR",
                "remote evaluation returned an invalid flag key",
            )
        if "value" not in result and (
            result.get("variant") is not None or result.get("reason") not in (None, "", "DEFAULT", "UNKNOWN")
        ):
            return failure("PARSE_ERROR", "remote evaluation selected a result without a value")
        if "value" in result:
            try:
                validate_json_value(result["value"], "remote value")
            except ValueError as error:
                return failure("PARSE_ERROR", str(error))
        metadata = _metadata(result.get("metadata"))
        variant_raw = result.get("variant")
        variant = variant_raw if isinstance(variant_raw, str) else None
        reason_raw = result.get("reason")
        reason = reason_raw if isinstance(reason_raw, str) else "UNKNOWN"
        return Resolution(
            value=result.get("value", default_value),
            variant=variant,
            reason=reason,
            metadata=metadata,
        )


def evaluation_context(context: Any) -> dict[str, Any]:
    if context is None:
        return {}
    result = dict(context.attributes)
    if context.targeting_key is not None:
        result["targetingKey"] = context.targeting_key
    return normalize_object(result, "evaluation context")


def normalize_object(value: Any, label: str) -> dict[str, Any]:
    normalized = _context_value(value, 0, set(), [MAX_JSON_NODES])
    if not isinstance(normalized, dict):  # pragma: no cover - root is constructed above
        raise TypeError(f"{label} must be an object")
    validate_json_value(normalized, label)
    return normalized


def _context_value(
    value: Any, depth: int, active: set[int], remaining: list[int]
) -> Any:
    if depth > 128:
        raise ValueError("evaluation context nesting exceeds depth 128")
    if remaining[0] == 0:
        raise ValueError(
            f"evaluation context exceeds JSON node budget {MAX_JSON_NODES}"
        )
    remaining[0] -= 1
    if value is None or isinstance(value, bool) or is_number(value):
        return value
    if isinstance(value, str):
        validate_json_value(value, "evaluation context")
        return value
    if isinstance(value, datetime) and value.utcoffset() is not None:
        utc = value.astimezone(timezone.utc).replace(tzinfo=None)
        encoded = utc.isoformat()
        return (encoded.rstrip("0") if utc.microsecond else encoded) + "Z"
    if hasattr(value, "isoformat"):
        encoded = value.isoformat()
        if isinstance(encoded, str):
            return encoded
        raise TypeError("evaluation context isoformat() must return a string")
    if isinstance(value, (list, tuple, dict)):
        identity = id(value)
        if identity in active:
            raise ValueError("evaluation context contains a circular value")
        active.add(identity)
        try:
            if isinstance(value, dict):
                normalized: dict[str, Any] = {}
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise TypeError("evaluation context object keys must be strings")
                    normalized[key] = _context_value(
                        item, depth + 1, active, remaining
                    )
                return normalized
            return [
                _context_value(item, depth + 1, active, remaining)
                for item in value
            ]
        finally:
            active.remove(identity)
    raise TypeError(f"evaluation context contains unsupported value {type(value)!r}")


def _metadata(value: Any) -> dict[str, bool | str | int | float]:
    if not isinstance(value, dict):
        return {}
    return {
        str(key): item
        for key, item in value.items()
        if isinstance(item, (bool, str)) or is_number(item)
    }


def _error_code(result: dict[str, Any]) -> str | None:
    if "errorCode" not in result:
        return None
    value = result["errorCode"]
    if not isinstance(value, str) or not value:
        raise ValueError("remote evaluation returned an invalid errorCode")
    return value
