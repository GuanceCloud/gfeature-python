from __future__ import annotations

import copy
from typing import Any


def normalize_snapshot(source: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schemaVersion": source.get("schemaVersion", 0),
        "evaluatorVersion": source.get("evaluatorVersion", 0),
        "project": source.get("project", ""),
        "environment": source.get("environment", ""),
        "revision": source.get("revision", 0),
    }
    for field in ("schemaVersion", "evaluatorVersion", "revision"):
        value = data[field]
        if isinstance(value, float) and value.is_integer():
            data[field] = int(value)
    _optional(data, source, "etag")
    _optional(data, source, "generatedAt")
    segments = source.get("segments")
    if isinstance(segments, dict) and segments:
        data["segments"] = {
            key: _normalize_segment(value) for key, value in segments.items()
        }
    elif segments is not None and not isinstance(segments, dict):
        data["segments"] = copy.deepcopy(segments)
    flags = source.get("flags")
    data["flags"] = (
        {key: _normalize_flag(value) for key, value in flags.items()}
        if isinstance(flags, dict)
        else copy.deepcopy(flags)
    )
    integrity = source.get("integrity")
    if integrity is not None:
        data["integrity"] = _normalize_integrity(integrity)
    return data


def _normalize_segment(source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return copy.deepcopy(source)  # type: ignore[return-value]
    data: dict[str, Any] = {"key": source.get("key", "")}
    _optional_list(data, source, "included")
    _optional_list(data, source, "excluded")
    conditions = source.get("conditions")
    if isinstance(conditions, list) and conditions:
        data["conditions"] = [_normalize_condition(value) for value in conditions]
    elif conditions is not None and not isinstance(conditions, list):
        data["conditions"] = copy.deepcopy(conditions)
    return data


def _normalize_flag(source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return copy.deepcopy(source)  # type: ignore[return-value]
    data: dict[str, Any] = {
        "key": source.get("key", ""),
        "type": source.get("type", ""),
        "enabled": source.get("enabled", False),
        "offVariant": source.get("offVariant", ""),
        "variants": copy.deepcopy(source.get("variants")),
    }
    if "forcedVariantKey" in source:
        data["forcedVariantKey"] = copy.deepcopy(source["forcedVariantKey"])
    prerequisites = source.get("prerequisites")
    if isinstance(prerequisites, list) and prerequisites:
        data["prerequisites"] = [_normalize_prerequisite(value) for value in prerequisites]
    elif prerequisites is not None and not isinstance(prerequisites, list):
        data["prerequisites"] = copy.deepcopy(prerequisites)
    rules = source.get("rules")
    if isinstance(rules, list) and rules:
        data["rules"] = [_normalize_rule(value) for value in rules]
    elif rules is not None and not isinstance(rules, list):
        data["rules"] = copy.deepcopy(rules)
    metadata = source.get("metadata")
    if isinstance(metadata, dict) and metadata:
        data["metadata"] = copy.deepcopy(metadata)
    elif metadata is not None and not isinstance(metadata, dict):
        data["metadata"] = copy.deepcopy(metadata)
    return data


def _normalize_rule(source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return copy.deepcopy(source)  # type: ignore[return-value]
    data: dict[str, Any] = {"id": source.get("id", "")}
    _optional(data, source, "segment")
    window = source.get("timeWindow")
    if isinstance(window, dict):
        normalized_window: dict[str, Any] = {}
        _optional(normalized_window, window, "start")
        _optional(normalized_window, window, "end")
        data["timeWindow"] = normalized_window
    elif window is not None:
        data["timeWindow"] = copy.deepcopy(window)
    conditions = source.get("conditions")
    if isinstance(conditions, list) and conditions:
        data["conditions"] = [_normalize_condition(value) for value in conditions]
    elif conditions is not None and not isinstance(conditions, list):
        data["conditions"] = copy.deepcopy(conditions)
    if "matchTrafficBps" in source:
        data["matchTrafficBps"] = copy.deepcopy(source["matchTrafficBps"])
    if "conditionGroups" in source:
        groups = source["conditionGroups"]
        data["conditionGroups"] = (
            [
                [_normalize_condition(condition) for condition in group]
                if isinstance(group, list) else copy.deepcopy(group)
                for group in groups
            ]
            if isinstance(groups, list) else copy.deepcopy(groups)
        )
    serve = source.get("serve")
    if isinstance(serve, dict):
        data["serve"] = {"variant": serve.get("variant", "")}
    elif serve is not None:
        data["serve"] = copy.deepcopy(serve)
    percentage = source.get("percentage")
    if isinstance(percentage, list) and percentage:
        data["percentage"] = [_normalize_allocation(value) for value in percentage]
    elif percentage is not None and not isinstance(percentage, list):
        data["percentage"] = copy.deepcopy(percentage)
    return data


def _normalize_condition(source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return copy.deepcopy(source)  # type: ignore[return-value]
    data: dict[str, Any] = {
        "attribute": source.get("attribute", ""),
        "operator": source.get("operator", ""),
    }
    if source.get("value") is not None:
        data["value"] = copy.deepcopy(source["value"])
    _optional_list(data, source, "values")
    return data


def _normalize_prerequisite(source: Any) -> Any:
    if not isinstance(source, dict):
        return copy.deepcopy(source)
    return {
        "flagKey": source.get("flagKey", ""),
        "variant": source.get("variant", ""),
    }


def _normalize_allocation(source: Any) -> Any:
    if not isinstance(source, dict):
        return copy.deepcopy(source)
    weight = source.get("weight", 0)
    return {
        "variant": source.get("variant", ""),
        "weight": int(weight) if isinstance(weight, float) and weight.is_integer() else weight,
    }


def _normalize_integrity(source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return copy.deepcopy(source)  # type: ignore[return-value]
    data: dict[str, Any] = {
        "algorithm": source.get("algorithm", ""),
        "canonicalization": source.get("canonicalization", ""),
        "checksum": source.get("checksum", ""),
    }
    _optional(data, source, "keyId")
    _optional(data, source, "signatureAlgorithm")
    _optional(data, source, "signature")
    return data


def _optional(target: dict[str, Any], source: dict[str, Any], key: str) -> None:
    value = source.get(key)
    if value not in (None, ""):
        target[key] = copy.deepcopy(value)


def _optional_list(
    target: dict[str, Any], source: dict[str, Any], key: str
) -> None:
    value = source.get(key)
    if isinstance(value, list) and value:
        target[key] = copy.deepcopy(value)
    elif value is not None and not isinstance(value, list):
        target[key] = copy.deepcopy(value)
