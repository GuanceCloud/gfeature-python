from __future__ import annotations

from contextvars import ContextVar
from time import monotonic
from typing import TYPE_CHECKING, Any

from openfeature.flag_evaluation import FlagEvaluationOptions
from openfeature.hook import Hook

from .resolution import Resolution

if TYPE_CHECKING:
    from .telemetry import Telemetry


class DecisionRead(Hook):
    def __init__(self, key: str):
        self.key = key
        self.resolving = False
        self.hints: dict[str, Any] = {}
        self.started = monotonic()
        self.first: Telemetry | None = None
        self.candidates: dict[int, tuple[Telemetry, Resolution]] = {}

    def options(self, options: FlagEvaluationOptions | None) -> FlagEvaluationOptions:
        if options is not None:
            self.hints.update(options.hook_hints)
        return FlagEvaluationOptions(hooks=[*(options.hooks if options else []), self], hook_hints=self.hints)

    def before(self, hook_context: Any, hints: Any) -> None:
        self.resolving = True

    def after(self, hook_context: Any, details: Any, hints: Any) -> None:
        self.resolving = False

    def error(self, hook_context: Any, exception: Exception, hints: Any) -> None:
        self.resolving = False

    def observe(self, telemetry: Telemetry, result: Resolution | None = None) -> None:
        self.first = self.first or telemetry
        if result is not None:
            self.candidates[id(result.metadata)] = (telemetry, result)

    def finish(self, details: Any, fallback: Any) -> str | None:
        selected = self.candidates.get(id(details.flag_metadata))
        telemetry = selected[0] if selected else self.first if details.error_code else None
        code = details.error_code.value if details.error_code else ""
        result = Resolution(fallback if code else details.value, None if code else details.variant,
                            "ERROR" if code else details.reason, code, details.error_message or "")
        if selected and selected[1].error_code == code:
            result.metadata = selected[1].metadata
        if telemetry is not None:
            with telemetry.evaluation(self.key, self.started) as finish:
                if finish:
                    finish(result)
        match = result.metadata.get("gfeature.fallback_variant")
        return match if code and isinstance(match, str) else None


active_read: ContextVar[DecisionRead | None] = ContextVar("gfeature_decision", default=None)


def current_read(key: str) -> DecisionRead | None:
    read = active_read.get()
    return read if read is not None and read.resolving and read.key == key else None
