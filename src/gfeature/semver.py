"""Version comparisons for Studio targeting conditions."""

import operator
import re

_CORE = r"(?:0|[1-9][0-9]*)"
_IDENTIFIER = r"[0-9A-Za-z-]+"
_VERSION = re.compile(
    rf"({_CORE}(?:\.{_CORE})*)(?:-({_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    rf"(?:\+{_IDENTIFIER}(?:\.{_IDENTIFIER})*)?"
)
COMPARISONS = {
    "semver_equals": operator.eq,
    "semver_not_equals": operator.ne,
    "semver_less_than": operator.lt,
    "semver_less_or_equal": operator.le,
    "semver_greater_than": operator.gt,
    "semver_greater_or_equal": operator.ge,
}


VersionKey = tuple[tuple[tuple[int, str], ...], bool, tuple[tuple[int, int, str], ...]]


def version_key(value: object) -> VersionKey | None:
    if not isinstance(value, str) or not (match := _VERSION.fullmatch(value)):
        return None
    core = match[1].split(".")
    while core and core[-1] == "0":
        core.pop()
    prerelease = match[2].split(".") if match[2] else []
    if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in prerelease):
        return None
    # Comparing digit count first avoids machine-integer limits.
    numbers = tuple((len(part), part) for part in core)
    suffix = tuple((0, len(part), part) if part.isdigit() else (1, 0, part) for part in prerelease)
    return numbers, not prerelease, suffix


def matches_version(operator_name: str, actual: object, expected: object) -> bool:
    left, right = version_key(actual), version_key(expected)
    return left is not None and right is not None and COMPARISONS[operator_name](left, right)
