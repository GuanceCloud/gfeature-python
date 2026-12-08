"""Business branches derived from a single OpenFeature client evaluation."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from openfeature.client import OpenFeatureClient
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
from openfeature.flag_evaluation import FlagEvaluationDetails, FlagEvaluationOptions, FlagValueType

from .decision_observation import DecisionRead, active_read

T = TypeVar("T")
BranchSource = Literal["evaluation", "caller", "snapshot", "none"]


@dataclass(frozen=True)
class Decision(Generic[T]):
    value: T
    variant: str | None
    reason: str | None
    error_code: ErrorCode | None
    error_message: str | None
    branch_key: str | None
    branch_source: BranchSource


def _decision(details: FlagEvaluationDetails[T], default_value: T, branch: str | None, match: str | None) -> Decision[T]:
    if details.error_code is None:
        return Decision(details.value, details.variant, details.reason, None, details.error_message,
                        details.variant, "evaluation" if details.variant is not None else "none")
    source: BranchSource = "caller"
    if not branch:
        branch = match
        source = "snapshot" if branch is not None else "none"
    return Decision(default_value, None, "ERROR", details.error_code, details.error_message, branch, source)


def _read(flag_key: str, fallback: T, branch: str | None, options: FlagEvaluationOptions | None,
          evaluate: Callable[[FlagEvaluationOptions], FlagEvaluationDetails[T]]) -> Decision[T]:
    read = DecisionRead(flag_key)
    token = active_read.set(read)
    try:
        details = evaluate(read.options(options))
        match = read.finish(details, fallback)
        return _decision(details, fallback, branch, match)
    finally:
        active_read.reset(token)


def get_boolean_decision(
    client: OpenFeatureClient, flag_key: str, default_value: bool,
    context: EvaluationContext | None = None, *, branch: str | None = None, options: FlagEvaluationOptions | None = None,
) -> Decision[bool]:
    return _read(flag_key, default_value, branch, options,
                 lambda invocation: client.get_boolean_details(flag_key, default_value, context, invocation))


def get_string_decision(
    client: OpenFeatureClient, flag_key: str, default_value: str,
    context: EvaluationContext | None = None, *, branch: str | None = None, options: FlagEvaluationOptions | None = None,
) -> Decision[str]:
    return _read(flag_key, default_value, branch, options,
                 lambda invocation: client.get_string_details(flag_key, default_value, context, invocation))


def get_integer_decision(
    client: OpenFeatureClient, flag_key: str, default_value: int,
    context: EvaluationContext | None = None, *, branch: str | None = None, options: FlagEvaluationOptions | None = None,
) -> Decision[int]:
    return _read(flag_key, default_value, branch, options,
                 lambda invocation: client.get_integer_details(flag_key, default_value, context, invocation))


def get_float_decision(
    client: OpenFeatureClient, flag_key: str, default_value: float,
    context: EvaluationContext | None = None, *, branch: str | None = None, options: FlagEvaluationOptions | None = None,
) -> Decision[float]:
    return _read(flag_key, default_value, branch, options,
                 lambda invocation: client.get_float_details(flag_key, default_value, context, invocation))


def get_object_decision(
    client: OpenFeatureClient, flag_key: str, default_value: Sequence[FlagValueType] | Mapping[str, FlagValueType],
    context: EvaluationContext | None = None, *, branch: str | None = None, options: FlagEvaluationOptions | None = None,
) -> Decision[Sequence[FlagValueType] | Mapping[str, FlagValueType]]:
    return _read(flag_key, default_value, branch, options,
                 lambda invocation: client.get_object_details(flag_key, default_value, context, invocation))
