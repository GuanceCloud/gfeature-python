from __future__ import annotations

import os
import time
from urllib.parse import urlsplit
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import metrics, trace
from opentelemetry._logs import SeverityNumber, get_logger
from opentelemetry.trace import SpanKind, Status, StatusCode
from openfeature.hook import Hook

from .config import Config
from .datakit_metrics import DataKitMeter
from .decision_observation import active_read
from .resolution import Resolution, error_resolution

INSTRUMENTATION_NAME = "gfeature-python"


_METRIC_KEYS = frozenset(("gfeature.flag_version", "gfeature.snapshot_revision", "gfeature.rule_id", "gfeature.source"))
_KNOWN_KEYS = _METRIC_KEYS.union((
    "gfeature.override", "gfeature.prerequisite_flag", "gfeature.prerequisite_variant",
    "gfeature.evaluation_reason", "gfeature.snapshot_age_ms",
))


def _metadata_name(key: str) -> str:
    if key in _KNOWN_KEYS:
        return key.replace(".", "_")
    return "gfeature_meta_" + "".join(
        chr(byte) if 97 <= byte <= 122 or 48 <= byte <= 57 else f"_{byte:02x}"
        for byte in key.encode("utf-8")
    )


def _dataway_metrics_configured() -> bool:
    protocol = os.getenv("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL") or os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL")
    if os.getenv("OTEL_SDK_DISABLED", "").lower() == "true" or (protocol and protocol != "http/protobuf"):
        return False
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or (
        os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/") + "/v1/metrics"
    )
    headers = os.getenv("OTEL_EXPORTER_OTLP_METRICS_HEADERS") or os.getenv("OTEL_EXPORTER_OTLP_HEADERS") or ""
    fields = {}
    for entry in headers.split(","):
        key, _, value = entry.strip().partition("=")
        fields[key.lower()] = value.strip()
    exporters = {name.strip() for name in (os.getenv("OTEL_METRICS_EXPORTER") or "otlp").split(",")}
    try:
        url = urlsplit(endpoint)
        return ("otlp" in exporters and "none" not in exporters
                and url.scheme in ("http", "https") and bool(url.hostname) and url.path == "/otel/v1/metrics"
                and bool(fields.get("x-token")) and fields.get("to-headless") == "true")
    except ValueError:
        return False


class Telemetry:
    def __init__(self, config: Config):
        self._metric_keys = _METRIC_KEYS.union(config.telemetry.metric_metadata_keys)
        self.enabled = not config.telemetry.disabled
        self.direct = DataKitMeter.configured() if self.enabled else None
        self.metrics_configured = self.enabled and (
            self.direct is not None or config.telemetry.meter_provider is not None or _dataway_metrics_configured()
        )
        self._logs = get_logger(INSTRUMENTATION_NAME, logger_provider=config.telemetry.logger_provider)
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
    def evaluation(self, flag_key: str, started: float | None = None) -> Iterator[Any]:
        if not self.enabled:
            yield None
            return
        attributes = self._attributes(
            **{"gfeature.flag_key": flag_key, "feature_flag.key": flag_key}
        )
        started = time.monotonic() if started is None else started
        start_ns = time.time_ns() - int((time.monotonic() - started) * 1_000_000_000)
        with self._tracer.start_as_current_span(
            "gfeature.evaluate", attributes=attributes, start_time=start_ns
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
        if resolution.error_code:
            if isinstance(resolution.value, bool):
                result["gfeature.fallback_boolean"] = resolution.value
            fallback = resolution.metadata.get("gfeature.fallback_variant")
            if isinstance(fallback, str):
                result["gfeature.fallback_variant"] = fallback
        metric_attrs = result.copy()
        for key, value in resolution.metadata.items():
            if resolution.error_code and key == "gfeature.fallback_variant":
                continue
            name = _metadata_name(key)
            result[name] = value
            if key in self._metric_keys and not (isinstance(value, str) and len(value.encode("utf-8")) > 512):
                metric_attrs[name] = value
        self._evaluations.add(1, metric_attrs)
        self._evaluation_duration.record((time.monotonic() - started) * 1000, metric_attrs)
        self._logs.emit(body="gfeature.evaluate", attributes=result, severity_number=SeverityNumber.INFO)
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
        hook_context.hook_data["provider_before"] = True
        self._telemetry.record_hook("before", hook_context.flag_key)
        return None

    def after(self, hook_context: Any, details: Any, hints: Any) -> None:
        self._telemetry.record_hook("after", hook_context.flag_key)

    def error(self, hook_context: Any, exception: Exception, hints: Any) -> None:
        self._telemetry.record_hook("error", hook_context.flag_key, exception)

    def finally_after(self, hook_context: Any, details: Any, hints: Any) -> None:
        self._telemetry.record_hook("finally", hook_context.flag_key)
        read = active_read.get()
        if read is not None and hints is read.hints:
            read.observe(self._telemetry)
            return
        if (details.error_code in ("PROVIDER_NOT_READY", "PROVIDER_FATAL")
                and not hook_context.hook_data.get("provider_before")):
            with self._telemetry.evaluation(hook_context.flag_key) as finish:
                if finish:
                    finish(error_resolution(details.value, details.error_code.value, details.error_message or ""))
