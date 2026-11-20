from __future__ import annotations

from collections import deque
from typing import Any

from .evaluator import values_equal
from .snapshot import Snapshot


def same_revision(current: Snapshot, candidate: Snapshot) -> bool:
    if current.etag and current.etag != candidate.etag:
        return False
    left = current.data
    right = candidate.data
    left.pop("integrity", None)
    right.pop("integrity", None)
    if not current.etag:
        left.pop("etag", None)
        right.pop("etag", None)
    return values_equal(left, right)


def changed_flag_keys(current: Snapshot, candidate: Snapshot) -> list[str]:
    left = current.data
    right = candidate.data
    changed_segments = {
        key
        for key in set(left.get("segments", {})) | set(right.get("segments", {}))
        if not values_equal(left.get("segments", {}).get(key), right.get("segments", {}).get(key))
    }
    changed: set[str] = set()
    left_flags = left["flags"]
    right_flags = right["flags"]
    for key in set(left_flags) | set(right_flags):
        if not values_equal(left_flags.get(key), right_flags.get(key)):
            changed.add(key)
            continue
        for rule in right_flags[key].get("rules", []):
            if rule.get("segment") in changed_segments:
                changed.add(key)
                break
    _add_prerequisite_dependents(changed, left_flags, right_flags)
    return sorted(changed)


def _add_prerequisite_dependents(
    changed: set[str], *flag_sets: dict[str, dict[str, Any]]
) -> None:
    reverse: dict[str, set[str]] = {}
    for flags in flag_sets:
        for dependent, flag in flags.items():
            for prerequisite in flag.get("prerequisites", []):
                reverse.setdefault(prerequisite["flagKey"], set()).add(dependent)
    queue = deque(changed)
    while queue:
        key = queue.popleft()
        for dependent in reverse.get(key, set()):
            if dependent not in changed:
                changed.add(dependent)
                queue.append(dependent)
