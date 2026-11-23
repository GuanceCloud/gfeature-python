from __future__ import annotations

from collections.abc import Callable
from typing import Any

SNAPSHOT = frozenset({"schemaVersion", "evaluatorVersion", "project", "environment", "revision", "etag", "generatedAt", "segments", "flags", "integrity"})
SEGMENT = frozenset({"key", "included", "excluded", "conditions"})
FLAG = frozenset({"key", "type", "enabled", "offVariant", "forcedVariantKey", "variants", "prerequisites", "rules", "metadata"})
PREREQUISITE = frozenset({"flagKey", "variant"})
RULE = frozenset({"id", "segment", "timeWindow", "conditions", "conditionGroups", "matchTrafficBps", "serve", "percentage"})
WINDOW = frozenset({"start", "end"})
CONDITION = frozenset({"attribute", "operator", "value", "values"})
SERVE = frozenset({"variant"})
ALLOCATION = frozenset({"variant", "weight"})
INTEGRITY = frozenset({"algorithm", "canonicalization", "checksum", "keyId", "signatureAlgorithm", "signature"})


def validate_snapshot_shape(snapshot: dict[str, Any]) -> None:
    _allowed(snapshot, SNAPSHOT, "snapshot")
    _entries(snapshot.get("segments"), _segment)
    _entries(snapshot.get("flags"), _flag)
    _shape(snapshot.get("integrity"), INTEGRITY, "integrity")


def _segment(value: Any) -> None:
    _shape(value, SEGMENT, "segment", lambda item: _conditions(item.get("conditions")))


def _flag(value: Any) -> None:
    def visit(item: dict[str, Any]) -> None:
        _list(item.get("prerequisites"), lambda entry: _shape(entry, PREREQUISITE, "prerequisite"))
        _list(item.get("rules"), _rule)

    _shape(value, FLAG, "flag", visit)


def _rule(value: Any) -> None:
    def visit(item: dict[str, Any]) -> None:
        _shape(item.get("timeWindow"), WINDOW, "time window")
        _conditions(item.get("conditions"))
        if "conditions" in item and "conditionGroups" in item:
            raise ValueError("conditions and conditionGroups cannot be combined")
        _list(item.get("conditionGroups"), lambda group: _list(group, _group_condition))
        _shape(item.get("serve"), SERVE, "serve")
        _list(item.get("percentage"), lambda entry: _shape(entry, ALLOCATION, "allocation"))

    _shape(value, RULE, "rule", visit)


def _conditions(value: Any) -> None:
    _list(value, lambda entry: _shape(entry, CONDITION, "condition"))


def _group_condition(value: Any) -> None:
    def visit(item: dict[str, Any]) -> None:
        values = item.get("values")
        if "values" in item and (not isinstance(values, list) or not values):
            raise ValueError("group condition values must be a non-empty array")

    _shape(value, CONDITION, "condition", visit)


def _entries(value: Any, visit: Callable[[Any], None]) -> None:
    if isinstance(value, dict):
        for entry in value.values():
            visit(entry)


def _list(value: Any, visit: Callable[[Any], None]) -> None:
    if isinstance(value, list):
        for entry in value:
            visit(entry)


def _shape(
    value: Any,
    keys: frozenset[str],
    label: str,
    visit: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    if not isinstance(value, dict):
        return
    _allowed(value, keys, label)
    if visit is not None:
        visit(value)


def _allowed(value: dict[str, Any], keys: frozenset[str], label: str) -> None:
    unknown = next((key for key in value if key not in keys), None)
    if unknown is not None:
        raise ValueError(f"{label} contains unknown field {unknown!r}")
