from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from openfeature.hook import Hook

from .config import Config
from .datakit_metrics import DataKitMeter
from .resolution import Resolution

INSTRUMENTATION_NAME = "gfeature-python"


class Telemetry:
    def __init__(self, config: Config):
        self.enabled = not config.telemetry.disabled
        self.direct = DataKitMeter.configured() if self.enabled else None
        if not self.enabled:
            return
        self._base = {
            "gfeature.project": config.project,
            "gfeature.environment": config.environment,
            "gfeature.mode": config.mode.value,
            "feature_flag.provider.name": "gfeature",
        }
        self._tracer = trace.get_tracer(
            INSTRUMENTATION_NAME,
            tracer_provider=config.telemetry.tracer_provider,
        )
        meter = self.direct or metrics.get_meter(
            INSTRUMENTATION_NAME,
            meter_provider=config.telemetry.meter_provider,
        )
        self._evaluations = meter.create_counter("gfeature.evaluations")
        self._evaluation_duration = meter.create_histogram(
            "gfeature.evaluation.duration", unit="ms"
        )
        self._refreshes = meter.create_counter("gfeature.snapshot.refreshes")
        self._refresh_duration = meter.create_histogram(
            "gfeature.snapshot.refresh.duration", unit="ms"
        )
        self._health_checks = meter.create_counter("gfeature.center.health_checks")
        self._health_duration = meter.create_histogram(
            "gfeature.center.health_check.duration", unit="ms"
        )
        self._sse_connections = meter.create_counter("gfeature.sse.connections")
        self._sse_events = meter.create_counter("gfeature.sse.events")
        self._hooks = meter.create_counter("gfeature.hook.invocations")
        self._tracking = meter.create_counter("gfeature.tracking.events")

    @contextmanager
    def evaluation(self, flag_key: str) -> Iterator[Any]:
        if not self.enabled:
            yield None
            return
        attributes = self._attributes(
            **{"gfeature.flag_key": flag_key, "feature_flag.key": flag_key}
        )
        started = time.monotonic()
        with self._tracer.start_as_current_span(
            "gfeature.evaluate", attributes=attributes
        ) as span:
            yield lambda resolution: self._finish_evaluation(
                span, resolution, started, attributes
            )

    @contextmanager
    def operation(self, name: str) -> Iterator[Any]:
        if not self.enabled:
            yield None
            return
        started = time.monotonic()
        with self._tracer.start_as_current_span(
            name, kind=SpanKind.CLIENT, attributes=self._base
        ) as span:
            yield lambda error=None: self._finish_operation(
                name, span, error, started
            )

    def record_sse_event(self, event_type: str) -> None:
        if not self.enabled:
            return
        label = "snapshot" if event_type == "snapshot" else "other"
        attributes = self._attributes(**{"gfeature.sse.event_type": label})
        self._sse_events.add(1, attributes)
        trace.get_current_span().add_event("gfeature.sse.event", attributes)

    def record_hook(self, stage: str, flag_key: str, error: Exception | None = None) -> None:
        if not self.enabled:
            return
        attributes = self._attributes(
            **{"gfeature.hook.stage": stage, "gfeature.flag_key": flag_key}
        )
        self._hooks.add(1, attributes)
        span = trace.get_current_span()
        span.add_event(f"gfeature.hook.{stage}", attributes)
        if error is not None:
            span.record_exception(error)

    def record_tracking(self, name: str, error: Exception | None) -> None:
        if not self.enabled:
            return
        attributes = self._attributes(
            **{
                "gfeature.tracking.name": name,
                "gfeature.outcome": "error" if error else "success",
            }
        )
        self._tracking.add(1, attributes)
        trace.get_current_span().add_event("gfeature.track", attributes)

    def _finish_evaluation(
        self,
        span: Any,
        resolution: Resolution,
        started: float,
        attributes: dict[str, Any],
    ) -> None:
        outcome = "error" if resolution.error_code else "success"
        result = {
            **attributes,
            "gfeature.outcome": outcome,
            "gfeature.reason": resolution.reason,
            "gfeature.error_code": resolution.error_code,
            "feature_flag.result.reason": resolution.reason,
            "feature_flag.result.variant": resolution.variant or "",
            "error.type": resolution.error_code,
        }
        self._evaluations.add(1, result)
        self._evaluation_duration.record((time.monotonic() - started) * 1000, result)
        span.set_attributes(result)
        if resolution.error_code:
            span.set_status(Status(StatusCode.ERROR, resolution.error_message))

    def _finish_operation(
        self, name: str, span: Any, error: Exception | None, started: float
    ) -> None:
        attributes = self._attributes(
            **{"gfeature.outcome": "error" if error else "success"}
        )
        duration = (time.monotonic() - started) * 1000
        if name == "gfeature.snapshot.refresh":
            self._refreshes.add(1, attributes)
            self._refresh_duration.record(duration, attributes)
        elif name == "gfeature.center.health_check":
            self._health_checks.add(1, attributes)
            self._health_duration.record(duration, attributes)
        elif name == "gfeature.sse.connect":
            self._sse_connections.add(1, attributes)
        if error is not None:
            span.record_exception(error)
            span.set_status(Status(StatusCode.ERROR, str(error)))

    def _attributes(self, **extra: Any) -> dict[str, Any]:
        return {**self._base, **extra}


class TelemetryHook(Hook):
    def __init__(self, telemetry: Telemetry):
        self._telemetry = telemetry

    def before(self, hook_context: Any, hints: Any) -> None:
        self._telemetry.record_hook("before", hook_context.flag_key)
        return None

    def after(self, hook_context: Any, details: Any, hints: Any) -> None:
        self._telemetry.record_hook("after", hook_context.flag_key)

    def error(self, hook_context: Any, exception: Exception, hints: Any) -> None:
        self._telemetry.record_hook("error", hook_context.flag_key, exception)

    def finally_after(self, hook_context: Any, details: Any, hints: Any) -> None:
        self._telemetry.record_hook("finally", hook_context.flag_key)
