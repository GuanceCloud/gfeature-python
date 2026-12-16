from __future__ import annotations


import logging
import math
import os
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import OpenerDirector

from .revision_guard import SnapshotRevisionGuard


_DURATION = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)?$")


class Mode(str, Enum):
    LOCAL_SNAPSHOT = "local_snapshot"
    REMOTE_OFREP = "remote_ofrep"


TokenSource = Callable[[], str]
TrackingHandler = Callable[[Any], None]


@dataclass(frozen=True)
class TelemetryConfig:
    disabled: bool = False
    tracer_provider: Any | None = None
    meter_provider: Any | None = None
    exported_pipelines: Callable[[], Collection[str]] | None = None  # Deprecated; ignored.
    logger_provider: Any | None = None
    metric_metadata_keys: Collection[str] = ()


@dataclass(frozen=True)
class Config:
    project: str = ""
    environment: str = ""
    endpoint: str = ""
    api_key: str = field(default="", repr=False)
    token_source: TokenSource | None = None
    mode: Mode = Mode.LOCAL_SNAPSHOT
    http_opener: OpenerDirector | None = None
    refresh_interval: float = 30.0
    timeout: float = 2.0
    max_stale: float = 6 * 60 * 60
    max_payload_bytes: int = 8 << 20
    max_sse_event_bytes: int = 1 << 20
    retry_initial: float = 0.5
    retry_max: float = 30.0
    jitter_ratio: float = 0.2
    cache_dir: Path | str | None = None
    initial_snapshot: Mapping[str, Any] | None = None
    disable_sse: bool = False
    disable_remote_health_check: bool = False
    # Deprecated compatibility fields. Only empty keys and False are accepted.
    trusted_signing_keys: Mapping[str, Any] = field(default_factory=dict)
    require_signed_snapshots: bool = False
    snapshot_revision_guard: SnapshotRevisionGuard | None = None
    tracking_handler: TrackingHandler | None = None
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    logger: logging.Logger | None = None

    client_token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if self.require_signed_snapshots or self.trusted_signing_keys:
            raise ValueError("snapshot signing is disabled")
        if self.client_token:
            if not self.endpoint:
                raise ValueError("DataWay requires endpoint")
            if self.api_key or self.token_source or any(c in self.client_token for c in "\r\n"):
                raise ValueError("invalid or conflicting DataWay credentials")
        if not self.environment:
            raise ValueError("environment is required")
        if not self.project and not self.client_token:
            raise ValueError("project is required for direct Center connections")
        if (
            self.project in {".", ".."}
            or self.environment in {".", ".."}
            or any(c in self.project for c in "\r\n\x00")
            or any(c in self.environment for c in "\r\n\x00")
        ):
            raise ValueError("project and environment must not be dot segments or contain control characters")
        if any(c in self.api_key for c in "\r\n"):
            raise ValueError("api_key contains a newline")
        if self.mode not in (Mode.LOCAL_SNAPSHOT, Mode.REMOTE_OFREP):
            raise ValueError(f"unsupported provider mode {self.mode!r}")
        durations = (self.timeout, self.refresh_interval, self.max_stale)
        if any(not math.isfinite(value) or value <= 0 for value in durations):
            raise ValueError("timeout, refresh interval, and max stale must be positive")
        if (
            not math.isfinite(self.retry_initial)
            or not math.isfinite(self.retry_max)
            or self.retry_initial <= 0
            or self.retry_max < self.retry_initial
        ):
            raise ValueError("retry max must be at least retry initial")
        if not math.isfinite(self.jitter_ratio) or not 0 <= self.jitter_ratio <= 1:
            raise ValueError("jitter ratio must be between 0 and 1")
        if (
            isinstance(self.max_payload_bytes, bool)
            or not isinstance(self.max_payload_bytes, int)
            or not 1024 <= self.max_payload_bytes <= 1 << 30
        ):
            raise ValueError("max payload bytes must be between 1 KiB and 1 GiB")
        if (
            isinstance(self.max_sse_event_bytes, bool)
            or not isinstance(self.max_sse_event_bytes, int)
            or not 1024 <= self.max_sse_event_bytes <= 16 << 20
        ):
            raise ValueError("max SSE event bytes must be between 1 KiB and 16 MiB")
        if self.mode is Mode.REMOTE_OFREP and not self.endpoint:
            raise ValueError("remote OFREP mode requires endpoint")
        if self.mode is Mode.REMOTE_OFREP and self.snapshot_revision_guard is not None:
            raise ValueError(
                "snapshot revision guard is only supported in local snapshot mode"
            )
        if self.snapshot_revision_guard is not None and not callable(
            getattr(self.snapshot_revision_guard, "check_and_advance", None)
        ):
            raise ValueError("snapshot revision guard must implement check_and_advance")
        if (
            self.mode is Mode.LOCAL_SNAPSHOT
            and not self.endpoint
            and self.initial_snapshot is None
            and self.cache_dir is None
        ):
            raise ValueError(
                "local snapshot mode requires endpoint, initial snapshot, or cache directory"
            )
        endpoint = self.endpoint.rstrip("/")
        if endpoint:
            if any(c in endpoint for c in "\r\n\t\x00"):
                raise ValueError("endpoint must not contain control characters")
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
            ):
                raise ValueError(
                    "endpoint must be an absolute HTTP URI without credentials"
                )
            if parsed.query or parsed.fragment:
                raise ValueError("endpoint must not contain a query or fragment")
        object.__setattr__(self, "endpoint", endpoint)
        if self.cache_dir is not None:
            object.__setattr__(self, "cache_dir", Path(self.cache_dir))
        if self.logger is None:
            object.__setattr__(self, "logger", logging.getLogger("gfeature"))

    def matches_snapshot_scope(self, project: str, environment: str) -> bool:
        return environment == self.environment and (bool(self.client_token) or project == self.project)

    def runtime_url(self, path: str) -> str:
        return self.endpoint + ("/v1/gfeature" if self.client_token else "") + path


def load_config_from_env() -> Config:
    def duration(name: str, default: float) -> float:
        value = os.getenv(name)
        return default if not value else _parse_duration(value)

    def boolean(name: str, default: bool = False) -> bool:
        value = os.getenv(name)
        if value is None:
            return default
        if value.lower() in {"1", "true", "yes", "on"}:
            return True
        if value.lower() in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"{name} must be a boolean")

    return Config(
        endpoint=os.getenv("GFEATURE_ENDPOINT", ""),
        project=os.getenv("GFEATURE_PROJECT", ""),
        environment=os.getenv("GFEATURE_ENVIRONMENT", ""),
        client_token=os.getenv("GFEATURE_CLIENT_TOKEN", ""),
        api_key=os.getenv("GFEATURE_API_KEY", ""),
        mode=Mode(os.getenv("GFEATURE_MODE") or Mode.LOCAL_SNAPSHOT.value),
        cache_dir=os.getenv("GFEATURE_CACHE_DIR") or None,
        refresh_interval=duration("GFEATURE_REFRESH_INTERVAL", 30.0),
        timeout=duration("GFEATURE_TIMEOUT", 2.0),
        max_stale=duration("GFEATURE_MAX_STALE", 6 * 60 * 60),
        retry_initial=duration("GFEATURE_RETRY_INITIAL", 0.5),
        retry_max=duration("GFEATURE_RETRY_MAX", 30.0),
        jitter_ratio=float(os.getenv("GFEATURE_JITTER_RATIO", "0.2")),
        max_payload_bytes=int(os.getenv("GFEATURE_MAX_PAYLOAD_BYTES", str(8 << 20))),
        max_sse_event_bytes=int(
            os.getenv("GFEATURE_MAX_SSE_EVENT_BYTES", str(1 << 20))
        ),
        disable_sse=boolean("GFEATURE_DISABLE_SSE"),
        disable_remote_health_check=boolean(
            "GFEATURE_DISABLE_REMOTE_HEALTH_CHECK"
        ),
        require_signed_snapshots=boolean("GFEATURE_REQUIRE_SIGNED_SNAPSHOTS"),
        telemetry=TelemetryConfig(
            disabled=boolean("GFEATURE_DISABLE_TELEMETRY")
        ),
    )


def _parse_duration(value: str) -> float:
    match = _DURATION.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid duration {value!r}")
    amount = float(match.group(1))
    return amount * {None: 1.0, "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[
        match.group(2)
    ]
