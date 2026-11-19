from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import math
import threading
from typing import Any

from openfeature.evaluation_context import EvaluationContext
from openfeature.event import ProviderEventDetails
from openfeature.exception import ErrorCode, ProviderNotReadyError
from openfeature.flag_evaluation import FlagResolutionDetails
from openfeature.provider import AbstractProvider, Metadata
from openfeature.track import TrackingEventDetails

from .config import Config, Mode
from .diagnostics import Diagnostics
from .ofrep import OfrepClient, evaluation_context as context_map, normalize_object
from .resolution import Resolution, error_resolution
from .runtime import RuntimeEvents, SnapshotRuntime
from .telemetry import Telemetry, TelemetryHook


@dataclass(frozen=True)
class TrackingEvent:
    name: str
    targeting_key: str
    context: dict[str, Any]
    value: float
    attributes: dict[str, Any]


class GFeatureProvider(AbstractProvider):
    def __init__(self, config: Config):
        if config.cache_dir is not None and config.client_token:
            digest = hashlib.sha256((config.endpoint + "\0" + config.client_token).encode()).hexdigest()
            config = replace(config, cache_dir=Path(config.cache_dir) / ("dataway-" + digest))
        super().__init__()
        self._config = config
        self._telemetry = Telemetry(config)
        self._hook = TelemetryHook(self._telemetry) if self._telemetry.enabled else None
        self._operation_lock = threading.RLock()
        events = RuntimeEvents(
            stale=self._emit_stale,
            ready=self._emit_ready,
            changed=self._emit_changed,
            error=self._emit_error,
        )
        self._runtime = SnapshotRuntime(config, self._telemetry, events)
        self._ofrep = OfrepClient(config, self._runtime.transport, self._telemetry)

    def get_metadata(self) -> Metadata:
        return Metadata(name="gfeature")

    def get_provider_hooks(self) -> list[Any]:
        return [self._hook] if self._hook is not None else []

    def initialize(self, evaluation_context: EvaluationContext) -> None:
        with self._operation_lock:
            if self._runtime.ready_for_evaluation():
                return
            try:
                if (
                    self._config.mode is Mode.REMOTE_OFREP
                    and not self._config.disable_remote_health_check
                ):
                    self.check_health()
                self._runtime.initialize()
            except Exception as error:
                self._runtime.record_error("init", error)
                raise ProviderNotReadyError(str(error)) from error
            self._runtime.clear_error("init")

    def shutdown(self) -> None:
        with self._operation_lock:
            self._runtime.shutdown()

    def resolve_boolean_details(
        self,
        flag_key: str,
        default_value: bool,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[bool]:
        resolution = self._resolve(flag_key, default_value, evaluation_context)
        if not isinstance(resolution.value, bool):
            resolution = error_resolution(
                default_value, "TYPE_MISMATCH", "resolved value is not boolean"
            )
        return self._details(resolution)

    def resolve_string_details(
        self,
        flag_key: str,
        default_value: str,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[str]:
        resolution = self._resolve(flag_key, default_value, evaluation_context)
        if not isinstance(resolution.value, str):
            resolution = error_resolution(
                default_value, "TYPE_MISMATCH", "resolved value is not string"
            )
        return self._details(resolution)

    def resolve_integer_details(
        self,
        flag_key: str,
        default_value: int,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[int]:
        resolution = self._resolve(flag_key, default_value, evaluation_context)
        value = resolution.value
        valid = _runtime_number(value) and (
            isinstance(value, int) or value.is_integer()
        )
        if not valid:
            resolution = error_resolution(
                default_value, "TYPE_MISMATCH", "resolved value is not an integer"
            )
        else:
            resolution.value = int(value)
        return self._details(resolution)

    def resolve_float_details(
        self,
        flag_key: str,
        default_value: float,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[float]:
        resolution = self._resolve(flag_key, default_value, evaluation_context)
        value = resolution.value
        if not _runtime_number(value):
            resolution = error_resolution(
                default_value, "TYPE_MISMATCH", "resolved value is not a number"
            )
        else:
            try:
                resolution.value = float(value)
            except OverflowError:
                resolution = error_resolution(
                    default_value, "TYPE_MISMATCH", "resolved number is out of range"
                )
        return self._details(resolution)

    def resolve_object_details(
        self,
        flag_key: str,
        default_value: Any,
        evaluation_context: EvaluationContext | None = None,
    ) -> FlagResolutionDetails[Any]:
        resolution = self._resolve(flag_key, default_value, evaluation_context)
        if not isinstance(resolution.value, (dict, list)):
            resolution = error_resolution(
                default_value, "TYPE_MISMATCH", "resolved value is not an object"
            )
        return self._details(resolution)

    def track(
        self,
        tracking_event_name: str,
        evaluation_context: EvaluationContext | None = None,
        tracking_event_details: TrackingEventDetails | None = None,
    ) -> None:
        if not self._runtime.ready_for_evaluation():
            not_ready = RuntimeError("provider is not initialized")
            self._runtime.record_error("track", not_ready)
            self._telemetry.record_tracking(tracking_event_name, not_ready)
            return
        try:
            context = context_map(evaluation_context)
            details = tracking_event_details or TrackingEventDetails()
            value = float(details.value) if details.value is not None else 0.0
            if not math.isfinite(value):
                raise ValueError("tracking value must be finite")
            event = TrackingEvent(
                name=tracking_event_name,
                targeting_key=(
                    context["targetingKey"]
                    if isinstance(context.get("targetingKey"), str)
                    else ""
                ),
                context=context,
                value=value,
                attributes=normalize_object(dict(details.attributes), "tracking attributes"),
            )
        except (TypeError, ValueError) as caught:
            self._runtime.record_error("track", caught)
            self._telemetry.record_tracking(tracking_event_name, caught)
            return
        error: Exception | None = None
        if self._config.tracking_handler is not None:
            try:
                self._config.tracking_handler(event)
            except Exception as caught:
                error = caught
                self._runtime.record_error("track", caught)
        if error is None:
            self._runtime.clear_error("track")
        self._telemetry.record_tracking(tracking_event_name, error)

    def refresh(self) -> None:
        if self._config.mode is not Mode.LOCAL_SNAPSHOT:
            raise RuntimeError("refresh is only available in local snapshot mode")
        self._runtime.refresh()

    def check_health(self) -> None:
        with self._operation_lock:
            if self._runtime.is_closed():
                raise RuntimeError("provider is shut down")
            if not self._config.endpoint:
                raise RuntimeError("health check requires an endpoint")
            try:
                self._ofrep.check_health()
                self._runtime.clear_error("health")
            except Exception as error:
                self._runtime.record_error("health", error)
                raise

    def diagnostics(self) -> Diagnostics:
        return self._runtime.diagnostics()

    def update_trusted_signing_keys(self, keys: dict[str, Any]) -> None:
        self._runtime.update_trusted_signing_keys(keys)

    def _resolve(
        self,
        flag_key: str,
        default_value: Any,
        evaluation_context_value: EvaluationContext | None,
    ) -> Resolution:
        context: dict[str, Any]
        try:
            context = context_map(evaluation_context_value)
        except (TypeError, ValueError) as error:
            return error_resolution(default_value, "INVALID_CONTEXT", str(error))
        resolution = error_resolution(default_value, "GENERAL", "evaluation failed")
        with self._telemetry.evaluation(flag_key) as finish:
            try:
                if not self._runtime.ready_for_evaluation():
                    resolution = error_resolution(
                        default_value,
                        "PROVIDER_NOT_READY",
                        "provider is not initialized",
                    )
                elif self._config.mode is Mode.REMOTE_OFREP:
                    resolution = self._ofrep.evaluate(flag_key, default_value, context)
                else:
                    resolution = self._runtime.evaluate(
                        flag_key, default_value, context
                    )
                return resolution
            finally:
                if finish:
                    finish(resolution)

    @staticmethod
    def _details(resolution: Resolution) -> FlagResolutionDetails[Any]:
        return FlagResolutionDetails(
            value=resolution.value,
            variant=resolution.variant,
            reason=resolution.reason,
            error_code=_error_code(resolution.error_code),
            error_message=resolution.error_message or None,
            flag_metadata=resolution.metadata,
        )

    def _emit_stale(self, message: str) -> None:
        self.emit_provider_stale(
            ProviderEventDetails(message=message, error_code=ErrorCode.GENERAL)
        )

    def _emit_ready(self, revision: int) -> None:
        self.emit_provider_ready(
            ProviderEventDetails(
                message="gfeature snapshot refresh recovered",
                metadata={"revision": revision},
            )
        )

    def _emit_changed(self, flags: list[str], revision: int) -> None:
        self.emit_provider_configuration_changed(
            ProviderEventDetails(
                flags_changed=flags,
                message="gfeature snapshot changed",
                metadata={"revision": revision},
            )
        )

    def _emit_error(self, message: str) -> None:
        self.emit_provider_error(
            ProviderEventDetails(
                message=message, error_code=ErrorCode.PROVIDER_NOT_READY
            )
        )


def _runtime_number(value: Any) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool)
    ) or (
        isinstance(value, float) and math.isfinite(value)
    )


def _error_code(value: str) -> ErrorCode | None:
    if not value:
        return None
    try:
        return ErrorCode(value)
    except ValueError:
        return ErrorCode.GENERAL
