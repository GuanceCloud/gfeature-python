from __future__ import annotations

import base64
import math
from datetime import datetime, timedelta, timezone
import re
from typing import Any, cast

from .semver import COMPARISONS, version_key
from .version import EVALUATOR_VERSION, SNAPSHOT_SCHEMA_VERSION

MAX_PREREQUISITE_DEPTH = 64
MAX_JSON_NODES = 100_000
MAX_SAFE_INTEGER = (1 << 53) - 1
OPERATORS = {
    *COMPARISONS,
    "equals",
    "not_equals",
    "starts_with",
    "ends_with",
    "greater_than",
    "greater_or_equal",
    "less_than",
    "less_or_equal",
    "in",
    "not_in",
    "exists",
}


def validate_snapshot(snapshot: dict[str, Any]) -> None:
    _validate_json_value(snapshot, "snapshot")
    schema_version = snapshot.get("schemaVersion")
    if isinstance(schema_version, bool) or schema_version != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported snapshot schema version {snapshot.get('schemaVersion')}"
        )
    if isinstance(snapshot.get("evaluatorVersion"), bool) or snapshot.get("evaluatorVersion") != EVALUATOR_VERSION:
        raise ValueError(
            f"unsupported evaluator version {snapshot.get('evaluatorVersion')}"
        )
    if (
        not isinstance(snapshot.get("project"), str)
        or not snapshot["project"]
        or not isinstance(snapshot.get("environment"), str)
        or not snapshot["environment"]
    ):
        raise ValueError("project and environment are required")
    if (
        not _is_integer(snapshot.get("revision"))
        or snapshot["revision"] < 1
        or snapshot["revision"] > MAX_SAFE_INTEGER
    ):
        raise ValueError("revision must be a positive interoperable integer")
    etag = snapshot.get("etag", "")
    if not isinstance(etag, str) or "\r" in etag or "\n" in etag:
        raise ValueError("etag contains a newline")
    if "generatedAt" in snapshot:
        generated_at = _parse_datetime(snapshot["generatedAt"], "generated at")
        if generated_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("generated at is too far in the future")
    integrity = snapshot.get("integrity")
    if isinstance(integrity, dict) and integrity.get("signature") and "generatedAt" not in snapshot:
        raise ValueError("signed snapshot requires generated at")
    flags = snapshot.get("flags")
    if not isinstance(flags, dict) or not flags:
        raise ValueError("snapshot must contain at least one flag")
    segments = snapshot.get("segments", {})
    if not isinstance(segments, dict):
        raise ValueError("segments must be an object")
    for key, segment in segments.items():
        _validate_segment(key, segment)
    for key, flag in flags.items():
        _validate_flag(key, flag, snapshot)
    _validate_prerequisite_graph(flags)
    _validate_integrity_shape(snapshot.get("integrity"))


def _validate_segment(key: str, segment: Any) -> None:
    if (
        not isinstance(key, str)
        or not isinstance(segment, dict)
        or not isinstance(segment.get("key"), str)
        or segment.get("key") != key
        or not key
    ):
        raise ValueError(f"segment key mismatch for {key!r}")
    included = segment.get("included", [])
    excluded = segment.get("excluded", [])
    conditions = segment.get("conditions", [])
    if not included and not excluded and not conditions:
        raise ValueError(f"segment {key!r} has no matching criteria")
    if not _string_list(included) or not _string_list(excluded):
        raise ValueError(f"segment {key!r} contains an invalid target key")
    overlap = set(included).intersection(excluded)
    if overlap:
        target = sorted(overlap)[0]
        raise ValueError(f"segment {key!r} both includes and excludes {target!r}")
    if not isinstance(conditions, list):
        raise ValueError(f"segment {key!r} conditions must be an array")
    for condition in conditions:
        _validate_condition(condition)


def _validate_flag(key: str, flag: Any, snapshot: dict[str, Any]) -> None:
    if (
        not isinstance(key, str)
        or not isinstance(flag, dict)
        or not isinstance(flag.get("key"), str)
        or flag.get("key") != key
        or not key
    ):
        raise ValueError(f"flag key mismatch for {key!r}")
    flag_type = flag.get("type")
    if flag_type not in {"boolean", "string", "number", "object"}:
        raise ValueError(f"flag {key!r} has unsupported type {flag_type!r}")
    if not isinstance(flag.get("enabled"), bool):
        raise ValueError(f"flag {key!r} enabled must be boolean")
    variants = flag.get("variants")
    if not isinstance(variants, dict) or not variants:
        raise ValueError(f"flag {key!r} has no variants")
    off_variant = flag.get("offVariant")
    if not isinstance(off_variant, str):
        raise ValueError(f"flag {key!r} off variant must be a string")
    if off_variant not in variants:
        raise ValueError(f"flag {key!r} references missing off variant {off_variant!r}")
    if "forcedVariantKey" in flag:
        forced = flag["forcedVariantKey"]
        if not isinstance(forced, str) or not forced or forced not in variants:
            raise ValueError("forcedVariantKey must reference an existing variant")
    for variant, value in variants.items():
        if not isinstance(variant, str):
            raise ValueError(f"flag {key!r} has a non-string variant")
        if not matches_type(value, flag_type):
            raise ValueError(
                f"flag {key!r} variant {variant!r} does not match type {flag_type!r}"
            )
    prerequisites = flag.get("prerequisites", [])
    if not isinstance(prerequisites, list):
        raise ValueError(f"flag {key!r} prerequisites must be an array")
    for prerequisite in prerequisites:
        if not isinstance(prerequisite, dict):
            raise ValueError(f"flag {key!r} has an invalid prerequisite")
        dependency_key = prerequisite.get("flagKey")
        if not isinstance(dependency_key, str) or not isinstance(
            prerequisite.get("variant"), str
        ):
            raise ValueError(f"flag {key!r} has an invalid prerequisite")
        dependency = snapshot["flags"].get(dependency_key)
        if dependency is None:
            raise ValueError(
                f"flag {key!r} prerequisite references missing flag {dependency_key!r}"
            )
        if prerequisite.get("variant") not in dependency.get("variants", {}):
            raise ValueError(f"flag {key!r} prerequisite references missing variant")
    rule_ids: set[str] = set()
    rules = flag.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError(f"flag {key!r} rules must be an array")
    for index, rule in enumerate(rules):
        _validate_rule(key, index, flag, rule, snapshot, rule_ids)
    metadata = flag.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"flag {key!r} metadata must be an object")
    for metadata_key, value in metadata.items():
        if not isinstance(metadata_key, str) or not _metadata_value(value):
            raise ValueError(
                f"flag {key!r} metadata {metadata_key!r} has unsupported value type"
            )


def _validate_rule(
    flag_key: str,
    index: int,
    flag: dict[str, Any],
    rule: Any,
    snapshot: dict[str, Any],
    rule_ids: set[str],
) -> None:
    if not isinstance(rule, dict):
        raise ValueError(f"flag {flag_key!r} rule {index} is invalid")
    rule_id = rule.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError(f"flag {flag_key!r} rule {index} has no id")
    if rule_id in rule_ids:
        raise ValueError(f"flag {flag_key!r} has duplicate rule id {rule_id!r}")
    rule_ids.add(rule_id)
    segment = rule.get("segment")
    if segment is not None and not isinstance(segment, str):
        raise ValueError(f"flag {flag_key!r} rule {rule_id!r} has invalid segment")
    if segment and segment not in snapshot.get("segments", {}):
        raise ValueError(
            f"flag {flag_key!r} rule {rule_id!r} references missing segment {segment!r}"
        )
    _validate_time_window(rule.get("timeWindow"))
    serve = rule.get("serve")
    percentage = rule.get("percentage", [])
    if serve is not None and percentage:
        raise ValueError(f"flag {flag_key!r} rule {rule_id!r} has both actions")
    if serve is None and not percentage:
        raise ValueError(f"flag {flag_key!r} rule {rule_id!r} has no action")
    if serve is not None:
        if (
            not isinstance(serve, dict)
            or not isinstance(serve.get("variant"), str)
            or serve.get("variant") not in flag["variants"]
        ):
            raise ValueError(f"flag {flag_key!r} rule {rule_id!r} has invalid variant")
    if percentage:
        if not isinstance(percentage, list):
            raise ValueError(f"flag {flag_key!r} rule {rule_id!r} percentage is invalid")
        total = 0
        for allocation in percentage:
            if not isinstance(allocation, dict):
                raise ValueError("percentage allocation is invalid")
            weight = allocation.get("weight")
            if not _is_integer(weight):
                raise ValueError("percentage weight must be a non-negative integer")
            valid_weight = cast(int, weight)
            if valid_weight < 0 or valid_weight > 10_000:
                raise ValueError("percentage weight must be between 0 and 10000")
            if not isinstance(allocation.get("variant"), str) or allocation.get(
                "variant"
            ) not in flag["variants"]:
                raise ValueError("percentage references a missing variant")
            total += valid_weight
        if total != 10000:
            raise ValueError(
                f"flag {flag_key!r} rule {rule_id!r} percentage total is {total}, want 10000"
            )
    conditions = rule.get("conditions", [])
    if not isinstance(conditions, list):
        raise ValueError("rule conditions must be an array")
    for condition in conditions:
        _validate_condition(condition)
    if "matchTrafficBps" in rule:
        exposure = rule["matchTrafficBps"]
        if (
            not isinstance(exposure, (int, float))
            or isinstance(exposure, bool)
            or not (0 <= exposure <= 10000)
            or int(exposure) != exposure
        ):
            raise ValueError("matchTrafficBps must be an integer between 0 and 10000")
    if "conditionGroups" in rule:
        groups = rule["conditionGroups"]
        if "conditions" in rule or not isinstance(groups, list):
            raise ValueError("conditionGroups must be an array and cannot be combined with conditions")
        for group in groups:
            if not isinstance(group, list) or not group:
                raise ValueError("condition group must be a non-empty array")
            for condition in group:
                _validate_condition(condition)


def _validate_condition(condition: Any) -> None:
    if (
        not isinstance(condition, dict)
        or not isinstance(condition.get("attribute"), str)
        or not condition.get("attribute")
    ):
        raise ValueError("condition attribute is required")
    operator = condition.get("operator")
    if not isinstance(operator, str):
        raise ValueError(f"unsupported operator {operator!r}")
    if operator not in OPERATORS:
        raise ValueError(f"unsupported operator {operator!r}")
    if operator in COMPARISONS and version_key(condition.get("value")) is None:
        raise ValueError(f"operator {operator!r} requires a valid version string")
    if operator in {"equals", "not_equals"} and condition.get("value") is None:
        raise ValueError(f"operator {operator!r} requires value")
    if operator in {"starts_with", "ends_with"} and not isinstance(
        condition.get("value"), str
    ):
        raise ValueError(f"operator {operator!r} requires a string value")
    if operator in {
        "greater_than",
        "greater_or_equal",
        "less_than",
        "less_or_equal",
    } and not is_number(condition.get("value")):
        raise ValueError(f"operator {operator!r} requires a numeric value")
    if operator in {"in", "not_in"} and not condition.get("values"):
        raise ValueError(f"operator {operator!r} requires values")
    if "value" in condition:
        _validate_json_value(condition["value"], "condition value")
    if "values" in condition:
        values = condition["values"]
        if not isinstance(values, list):
            raise ValueError("condition values must be an array")
        for value in values:
            _validate_json_value(value, "condition value")


def _validate_time_window(window: Any) -> None:
    if window is None:
        return
    if not isinstance(window, dict) or not (window.get("start") or window.get("end")):
        raise ValueError("time window requires start or end")
    start = _parse_datetime(window["start"], "time window start") if window.get("start") else None
    end = _parse_datetime(window["end"], "time window end") if window.get("end") else None
    if start is not None and end is not None and start >= end:
        raise ValueError("time window start must be before end")


def _validate_prerequisite_graph(flags: dict[str, Any]) -> None:
    states: dict[str, int] = {}
    depths: dict[str, int] = {}

    def visit(key: str, path_depth: int) -> int:
        if path_depth > MAX_PREREQUISITE_DEPTH:
            raise ValueError(
                f"flag prerequisite chain at {key!r} exceeds depth {MAX_PREREQUISITE_DEPTH}"
            )
        if states.get(key) == 1:
            raise ValueError(f"flag prerequisite cycle includes {key!r}")
        if states.get(key) == 2:
            return depths[key]
        states[key] = 1
        depth = 1
        for prerequisite in flags[key].get("prerequisites", []):
            depth = max(depth, visit(prerequisite["flagKey"], path_depth + 1) + 1)
        if depth > MAX_PREREQUISITE_DEPTH:
            raise ValueError(
                f"flag prerequisite chain at {key!r} exceeds depth {MAX_PREREQUISITE_DEPTH}"
            )
        states[key] = 2
        depths[key] = depth
        return depth

    for key in flags:
        visit(key, 1)


def _validate_integrity_shape(integrity: Any) -> None:
    if integrity is None:
        return
    if not isinstance(integrity, dict):
        raise ValueError("snapshot integrity must be an object")
    if integrity.get("algorithm") != "sha256":
        raise ValueError("unsupported snapshot integrity algorithm")
    if integrity.get("canonicalization") != "JCS":
        raise ValueError("unsupported snapshot canonicalization")
    checksum = integrity.get("checksum", "")
    if not isinstance(checksum, str):
        raise ValueError("snapshot checksum must be a SHA-256 hex digest")
    try:
        digest = bytes.fromhex(checksum)
    except (TypeError, ValueError) as error:
        raise ValueError("snapshot checksum must be a SHA-256 hex digest") from error
    if len(checksum) != 64 or len(digest) != 32 or checksum.lower() != checksum:
        raise ValueError("snapshot checksum must be a SHA-256 hex digest")
    signature = integrity.get("signature", "")
    if not isinstance(signature, str):
        raise ValueError("snapshot signature metadata must be strings")
    if "keyId" in integrity and not isinstance(integrity["keyId"], str):
        raise ValueError("snapshot signature metadata must be strings")
    if "signatureAlgorithm" in integrity and not isinstance(
        integrity["signatureAlgorithm"], str
    ):
        raise ValueError("snapshot signature metadata must be strings")
    if not signature:
        if integrity.get("keyId") or integrity.get("signatureAlgorithm"):
            raise ValueError("snapshot signature metadata requires a signature")
        return
    if not integrity.get("keyId"):
        raise ValueError("signed snapshot requires key id")
    if integrity.get("signatureAlgorithm") != "ed25519":
        raise ValueError("unsupported snapshot signature algorithm")
    try:
        decoded = base64.b64decode(signature, validate=True)
    except (ValueError, TypeError) as error:
        raise ValueError("snapshot signature is not valid Ed25519 base64") from error
    if len(decoded) != 64:
        raise ValueError("snapshot signature is not valid Ed25519 base64")


def matches_type(value: Any, flag_type: str) -> bool:
    if flag_type == "boolean":
        return isinstance(value, bool)
    if flag_type == "string":
        return isinstance(value, str) and _valid_string(value)
    if flag_type == "number":
        return is_number(value)
    if flag_type == "object":
        if not isinstance(value, (dict, list)):
            return False
        try:
            _validate_json_value(value, "object variant")
        except ValueError:
            return False
        return True
    return False


def matches_runtime_type(value: Any, flag_type: str) -> bool:
    if flag_type == "boolean":
        return isinstance(value, bool)
    if flag_type == "string":
        return isinstance(value, str)
    if flag_type == "number":
        if isinstance(value, int):
            return not isinstance(value, bool)
        return isinstance(value, float) and math.isfinite(value)
    if flag_type == "object":
        return isinstance(value, (dict, list))
    return False


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) <= MAX_SAFE_INTEGER
    if isinstance(value, float):
        return math.isfinite(value) and (
            not value.is_integer() or abs(value) <= MAX_SAFE_INTEGER
        )
    return False


def _metadata_value(value: Any) -> bool:
    return (
        isinstance(value, bool)
        or isinstance(value, str) and _valid_string(value)
        or is_number(value)
    )


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, str) and bool(item) and _valid_string(item) for item in value
    )


def _valid_string(value: str) -> bool:
    return all(not 0xD800 <= ord(character) <= 0xDFFF for character in value)


_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$"
)


def parse_rfc3339(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or _RFC3339.fullmatch(value) is None:
        raise ValueError(f"{label} must be RFC3339 with timezone")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{label} must be RFC3339") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed


def _parse_datetime(value: Any, label: str) -> datetime:
    return parse_rfc3339(value, label)


def _validate_json_value(
    value: Any,
    label: str,
    depth: int = 0,
    active: set[int] | None = None,
    remaining: list[int] | None = None,
) -> None:
    if depth > 128:
        raise ValueError(f"{label} nesting exceeds depth 128")
    budget = remaining if remaining is not None else [MAX_JSON_NODES]
    if budget[0] == 0:
        raise ValueError(f"{label} exceeds JSON node budget {MAX_JSON_NODES}")
    budget[0] -= 1
    if value is None or isinstance(value, bool) or is_number(value):
        return
    if isinstance(value, str):
        if not _valid_string(value):
            raise ValueError(f"{label} contains an invalid Unicode string")
        return
    if isinstance(value, (list, dict)):
        seen = active if active is not None else set()
        identity = id(value)
        if identity in seen:
            raise ValueError(f"{label} contains a circular value")
        seen.add(identity)
        try:
            if isinstance(value, list):
                for item in value:
                    _validate_json_value(item, label, depth + 1, seen, budget)
            else:
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise ValueError(f"{label} object keys must be strings")
                    if not _valid_string(key):
                        raise ValueError(f"{label} contains an invalid Unicode object key")
                    _validate_json_value(item, label, depth + 1, seen, budget)
        finally:
            seen.remove(identity)
        return
    raise ValueError(f"{label} contains an unsupported value")


def validate_json_value(value: Any, label: str) -> None:
    _validate_json_value(value, label)
