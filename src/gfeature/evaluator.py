from __future__ import annotations

import hashlib
import copy
from datetime import datetime, timezone
from typing import Any, cast

from .resolution import Resolution, error_resolution
from .semver import COMPARISONS, matches_version
from .validator import MAX_PREREQUISITE_DEPTH, matches_runtime_type, parse_rfc3339


def evaluate(
    snapshot: dict[str, Any],
    flag_key: str,
    default_value: Any,
    context: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> Resolution:
    return _evaluate_flag(
        snapshot,
        flag_key,
        default_value,
        context or {},
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc),
        set(),
        {},
        {},
    )


def _evaluate_flag(
    snapshot: dict[str, Any],
    flag_key: str,
    default_value: Any,
    context: dict[str, Any],
    now: datetime,
    visiting: set[str],
    memo: dict[str, Resolution],
    segment_memo: dict[str, bool],
) -> Resolution:
    flag = snapshot["flags"].get(flag_key)
    if flag is None:
        return error_resolution(
            default_value, "FLAG_NOT_FOUND", f"flag {flag_key!r} was not found"
        )
    if not matches_runtime_type(default_value, flag["type"]):
        return error_resolution(
            default_value,
            "TYPE_MISMATCH",
            f"default value for {flag_key!r} does not match {flag['type']}",
        )
    if flag_key in visiting:
        return error_resolution(
            default_value, "PARSE_ERROR", f"flag prerequisite cycle reached {flag_key!r}"
        )
    if len(visiting) >= MAX_PREREQUISITE_DEPTH:
        return error_resolution(
            default_value,
            "PARSE_ERROR",
            f"flag prerequisite chain exceeds depth {MAX_PREREQUISITE_DEPTH}",
        )
    cached = memo.get(flag_key)
    if cached is not None:
        return cached
    if not flag["enabled"]:
        return _remember(
            memo,
            flag_key,
            _variant_resolution(snapshot, flag, flag["offVariant"], "DISABLED"),
        )

    forced = flag.get("forcedVariantKey")
    if forced:
        resolution = _variant_resolution(snapshot, flag, forced, "STATIC")
        if not resolution.error_code:
            resolution.metadata["gfeature.override"] = True
        return _remember(memo, flag_key, resolution)

    visiting.add(flag_key)
    try:
        for prerequisite in flag.get("prerequisites", []):
            dependency = snapshot["flags"].get(prerequisite["flagKey"])
            if dependency is None:
                return _remember(
                    memo,
                    flag_key,
                    error_resolution(
                        default_value,
                        "PARSE_ERROR",
                        f"prerequisite flag {prerequisite['flagKey']!r} is missing",
                    ),
                )
            dependency_default = dependency["variants"][dependency["offVariant"]]
            result = _evaluate_flag(
                snapshot,
                prerequisite["flagKey"],
                dependency_default,
                context,
                now,
                visiting,
                memo,
                segment_memo,
            )
            if result.error_code or result.variant != prerequisite["variant"]:
                resolution = _variant_resolution(
                    snapshot, flag, flag["offVariant"],
                    "PREREQUISITE_FAILED",
                )
                resolution.metadata["gfeature.prerequisite_flag"] = prerequisite[
                    "flagKey"
                ]
                resolution.metadata["gfeature.prerequisite_variant"] = prerequisite[
                    "variant"
                ]
                return _remember(memo, flag_key, resolution)
    finally:
        visiting.remove(flag_key)

    subject = context.get("targetingKey")
    targeting_key = subject if isinstance(subject, str) else ""
    for rule in flag.get("rules", []):
        if not _time_window_active(rule.get("timeWindow"), now):
            continue
        segment_key = rule.get("segment")
        if segment_key:
            if segment_key not in segment_memo:
                segment_memo[segment_key] = _segment_matches(
                    snapshot.get("segments", {})[segment_key], context
                )
            if not segment_memo[segment_key]:
                continue
        if not _rule_matches(rule, context):
            continue
        if not _in_rollout(flag_key, targeting_key, rule.get("matchTrafficBps", 10000)):
            continue
        if rule.get("serve") is not None:
            return _remember(
                memo,
                flag_key,
                _variant_resolution(
                    snapshot,
                    flag,
                    rule["serve"]["variant"],
                    "TARGETING_MATCH",
                    rule["id"],
                ),
            )
        percentage = rule.get("percentage", [])
        if percentage and targeting_key:
            variant = _split_variant(flag_key, targeting_key, percentage)
            return _remember(
                memo,
                flag_key,
                _variant_resolution(snapshot, flag, variant, "SPLIT", rule["id"]),
            )
    return _remember(
        memo,
        flag_key,
        _variant_resolution(snapshot, flag, flag["offVariant"], "DEFAULT"),
    )


def _rule_matches(rule: dict[str, Any], context: dict[str, Any]) -> bool:
    groups = rule.get("conditionGroups")
    if groups:
        return any(_conditions_match(group, context) for group in groups)
    return _conditions_match(rule.get("conditions", []), context)


def _in_rollout(flag_key: str, targeting_key: str, exposure: int) -> bool:
    return exposure == 10000 or (
        exposure > 0 and bool(targeting_key)
        and _bucket(f"{flag_key}:exposure:{targeting_key}") < exposure
    )


def _remember(
    memo: dict[str, Resolution], flag_key: str, resolution: Resolution
) -> Resolution:
    memo[flag_key] = resolution
    return resolution


def _variant_resolution(
    snapshot: dict[str, Any],
    flag: dict[str, Any],
    variant: str,
    reason: str,
    rule_id: str = "",
) -> Resolution:
    if variant not in flag["variants"]:
        return error_resolution(
            None,
            "PARSE_ERROR",
            f"variant {variant!r} is missing from flag {flag['key']!r}",
        )
    metadata = dict(flag.get("metadata", {}))
    metadata["gfeature.snapshot_revision"] = snapshot["revision"]
    metadata["gfeature.source"] = "snapshot"
    if rule_id:
        metadata["gfeature.rule_id"] = rule_id
    return Resolution(
        value=copy.deepcopy(flag["variants"][variant]),
        variant=variant,
        reason=reason,
        metadata=metadata,
    )


def _segment_matches(segment: dict[str, Any], context: dict[str, Any]) -> bool:
    targeting_key = context.get("targetingKey")
    if targeting_key and targeting_key in segment.get("excluded", []):
        return False
    if targeting_key and targeting_key in segment.get("included", []):
        return True
    conditions = segment.get("conditions", [])
    if conditions:
        return _conditions_match(conditions, context)
    return not segment.get("included")


def _time_window_active(window: dict[str, Any] | None, now: datetime) -> bool:
    if window is None:
        return True
    if window.get("start") and now < _parse_time(window["start"]):
        return False
    if window.get("end") and now >= _parse_time(window["end"]):
        return False
    return True


def _conditions_match(
    conditions: list[dict[str, Any]], context: dict[str, Any]
) -> bool:
    return all(_condition_matches(condition, context) for condition in conditions)


def _condition_matches(condition: dict[str, Any], context: dict[str, Any]) -> bool:
    operator = condition["operator"]
    exists = condition["attribute"] in context and context[condition["attribute"]] is not None
    if operator == "exists":
        return exists
    if not exists:
        return False
    left = context[condition["attribute"]]
    right = condition.get("value")
    if operator in COMPARISONS:
        return matches_version(operator, left, right)
    if operator == "equals":
        return values_equal(left, right)
    if operator == "not_equals":
        return not values_equal(left, right)
    if operator == "in":
        return any(values_equal(left, value) for value in condition.get("values", []))
    if operator == "not_in":
        return all(not values_equal(left, value) for value in condition.get("values", []))
    if operator == "starts_with":
        return isinstance(left, str) and isinstance(right, str) and left.startswith(right)
    if operator == "ends_with":
        return isinstance(left, str) and isinstance(right, str) and left.endswith(right)
    if not _numbers(left, right):
        return False
    left_number = float(cast(int | float, left))
    right_number = float(cast(int | float, right))
    if operator == "greater_than":
        return left_number > right_number
    if operator == "greater_or_equal":
        return left_number >= right_number
    if operator == "less_than":
        return left_number < right_number
    if operator == "less_or_equal":
        return left_number <= right_number
    return False


def values_equal(left: Any, right: Any) -> bool:
    if _numbers(left, right):
        return float(left) == float(right)
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            values_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            values_equal(a, b) for a, b in zip(left, right)
        )
    return bool(left == right)


def _numbers(left: Any, right: Any) -> bool:
    return (
        isinstance(left, (int, float))
        and not isinstance(left, bool)
        and isinstance(right, (int, float))
        and not isinstance(right, bool)
    )


def _bucket(value: str) -> int:
    digest = hashlib.sha256(value.encode()).digest()
    return int.from_bytes(digest[:8], "big") % 10000


def _split_variant(
    flag_key: str, targeting_key: str, allocations: list[dict[str, Any]]
) -> str:
    bucket = _bucket(f"{flag_key}:{targeting_key}")
    total = 0
    for allocation in allocations:
        total += allocation["weight"]
        if bucket < total:
            return str(allocation["variant"])
    return str(allocations[-1]["variant"])


def _parse_time(value: str) -> datetime:
    return parse_rfc3339(value, "time window").astimezone(timezone.utc)
