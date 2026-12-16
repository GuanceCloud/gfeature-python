from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, BinaryIO
from urllib.parse import quote

from .cache import CacheState, cache_state, load_cache, persist_invalidation, save_cache
from .config import Config, Mode
from .diagnostics import Diagnostics, ProviderState, SnapshotSource
from .jsonutil import loads
from .revision import changed_flag_keys, same_revision
from .resolution import Resolution, error_resolution
from .revision_guard import checkpoint_for_snapshot
from .snapshot import Snapshot
from .telemetry import Telemetry
from .transport import Transport
from .workers import DeliveryWorkers


def _tag_for_weak_comparison(tag: str) -> str:
    """Strip W/ only from a valid weak HTTP entity-tag."""
    return tag[2:] if re.fullmatch(r'W/"[!\x23-\x7e\x80-\xff]*"', tag) else tag


@dataclass(frozen=True)
class RuntimeEvents:
    stale: Callable[[str], None]
    ready: Callable[[int], None]
    changed: Callable[[list[str], int], None]
    error: Callable[[str], None]


class SnapshotRuntime:
    def __init__(
        self, config: Config, telemetry: Telemetry, events: RuntimeEvents
    ) -> None:
        self.config = config
        self.telemetry = telemetry
        self.transport = Transport(config)
        self.logger: logging.Logger = config.logger or logging.getLogger("gfeature")
        self._events = events
        self._state_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._workers: DeliveryWorkers | None = None
        self._stream: BinaryIO | None = None
        self._snapshot: Snapshot | None = None
        self._cache_state = CacheState()
        self._empty_floor = 0
        self._authority_sequence = 0
        self._empty = False
        self._loaded_at: datetime | None = None
        self._last_refresh: datetime | None = None
        self._source = SnapshotSource.NONE
        self._stale = False
        self._initialized = False
        self._stopping = False
        self._closed = False
        self._last_error = ""
        self._last_error_at: datetime | None = None
        self._last_error_operation = ""
        self._sse_connected = False
        self._last_sse_event: datetime | None = None
        self._last_sse_connect: datetime | None = None
        self._trusted_keys = dict(config.trusted_signing_keys)
        if config.initial_snapshot is not None:
            snapshot = Snapshot(config.initial_snapshot)
            self._verify_scope(snapshot)
            snapshot.verify(self._trusted_keys, config.require_signed_snapshots)
            self._snapshot = snapshot
            self._loaded_at = _now()
            self._source = SnapshotSource.INITIAL

    @property
    def quoted_project(self) -> str:
        return quote(self.config.project, safe="")

    @property
    def quoted_environment(self) -> str:
        return quote(self.config.environment, safe="")

    @property
    def stopping(self) -> bool:
        workers = self._workers
        return self._stopping or (workers is not None and workers.stopping)

    def initialize(self) -> bool:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("provider is shut down")
            if self._initialized:
                return self._stale
            self._stopping = False
            if self.config.mode is Mode.REMOTE_OFREP:
                self._initialized = True
                self._last_refresh = _now()
                return False
            self._sync_cache_state()
            initial = self.current_snapshot()
            if initial is not None:
                self._guard_snapshot(initial)
            self._load_cache()
            if self.config.endpoint:
                try:
                    self.refresh(emit_events=False)
                except Exception as error:
                    if self.current_snapshot() is None:
                        raise RuntimeError(
                            f"initial snapshot refresh failed: {error}"
                        ) from error
            if self.current_snapshot() is None and not self._empty:
                raise RuntimeError("no valid snapshot is available")
            with self._state_lock:
                if self._last_refresh is None:
                    self._last_refresh = self._loaded_at or _now()
                if not self.config.endpoint and self._source is SnapshotSource.CACHE:
                    self._mark_failure_locked(
                        "refresh", "using cached snapshot without an endpoint"
                    )
                    self._stale = True
                self._initialized = True
            if self.config.endpoint:
                self._workers = DeliveryWorkers(self)
                self._workers.start()
            return self._stale

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            if not self._initialized and self._workers is None:
                return
            self._stopping = True
            self._initialized = False
            workers = self._workers
            if workers is not None:
                workers.stop()
            with self._refresh_lock:
                pass
            self._workers = None
            self._stopping = False
            self.set_sse_connected(False)

    def ready_for_evaluation(self) -> bool:
        with self._lifecycle_lock:
            return self._initialized and not self._closed

    def is_closed(self) -> bool:
        with self._lifecycle_lock:
            return self._closed

    def refresh(self, emit_events: bool = True) -> None:
        if self._closed:
            raise RuntimeError("provider is shut down")
        if not self.config.endpoint:
            raise RuntimeError("refresh requires an endpoint")
        error: Exception | None = None
        with self.telemetry.operation("gfeature.snapshot.refresh") as finish:
            try:
                with self._refresh_lock:
                    if self._closed:
                        raise RuntimeError("provider is shut down")
                    try:
                        self._fetch_snapshot(emit_events)
                    except Exception as caught:
                        self._mark_refresh_failure(caught, emit_events)
                        raise
            except Exception as caught:
                error = caught
                raise
            finally:
                if finish:
                    finish(error)

    def evaluate(
        self, flag_key: str, default_value: Any, context: dict[str, Any],
        check: Callable[[Resolution], Resolution] | None = None,
        failure: Resolution | None = None,
    ) -> Resolution:
        if not self.ready_for_evaluation():
            return error_resolution(
                default_value, "PROVIDER_NOT_READY", "provider is not initialized"
            )
        try:
            self._sync_cache_state()
        except (OSError, ValueError):
            return error_resolution(
                default_value, "PROVIDER_NOT_READY", "snapshot cache state is unavailable"
            )
        with self._state_lock:
            snapshot = self._snapshot
            loaded_at = self._loaded_at
            last_refresh = self._last_refresh
            stale = self._stale
            empty = self._empty
        if empty:
            return error_resolution(default_value, "FLAG_NOT_FOUND", "published snapshot view is empty")
        if snapshot is None:
            return error_resolution(
                default_value, "PROVIDER_NOT_READY", "provider has no usable snapshot"
            )
        now = _now()
        if stale and last_refresh is not None:
            stale_age = (now - last_refresh).total_seconds()
            if stale_age < 0 or stale_age > self.config.max_stale:
                return error_resolution(
                    default_value, "GENERAL", "snapshot exceeded max stale duration"
                )
        resolution = failure or snapshot.evaluate(flag_key, default_value, context)
        if check and not resolution.error_code:
            resolution = check(resolution)
        if resolution.error_code:
            snapshot.annotate_fallback(flag_key, resolution)
        if stale and not resolution.error_code:
            resolution.reason = "STALE"
        if loaded_at is not None:
            resolution.metadata["gfeature.snapshot_age_ms"] = max(
                0, int((now - loaded_at).total_seconds() * 1000)
            )
        return resolution

    def current_snapshot(self) -> Snapshot | None:
        with self._state_lock:
            return self._snapshot

    def cache_state_for_stream(self) -> tuple[CacheState, int]:
        with self._state_lock:
            return self._cache_state, self._authority_sequence

    def reject_stream_authorization(self, state: tuple[CacheState, int], status: int) -> None:
        with self._refresh_lock:
            if not self._closed:
                self._sync_cache_state()
                if state == self.cache_state_for_stream():
                    self._invalidate_snapshot()
                    self._mark_refresh_failure(RuntimeError(f"SSE endpoint returned HTTP {status}"), True)

    def diagnostics(self) -> Diagnostics:
        with self._state_lock:
            state = ProviderState.NOT_READY
            if self._stopping:
                state = ProviderState.STOPPING
            elif self._initialized and self._stale:
                state = ProviderState.STALE
            elif self._initialized and (
                self.config.mode is Mode.REMOTE_OFREP or self._snapshot is not None or self._empty
            ):
                state = ProviderState.READY
            return Diagnostics(
                state=state,
                mode=self.config.mode,
                project=self.config.project,
                environment=self.config.environment,
                revision=(
                    self._snapshot.revision
                    if self._snapshot
                    else self._cache_state.empty_revision if self._empty else 0
                ),
                etag=self._snapshot.etag if self._snapshot else "",
                snapshot_source=self._source,
                loaded_at=self._loaded_at,
                last_refresh_at=self._last_refresh,
                last_error=self._last_error,
                last_error_at=self._last_error_at,
                last_error_operation=self._last_error_operation,
                sse_connected=self._sse_connected,
                last_sse_event_at=self._last_sse_event,
            )

    def update_trusted_signing_keys(self, keys: Mapping[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("provider is shut down")
        raise ValueError("snapshot signing is disabled")

    def set_stream(self, stream: BinaryIO | None) -> None:
        with self._state_lock:
            self._stream = stream

    def close_stream(self) -> None:
        import socket as socket_module

        with self._state_lock:
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                fp = getattr(stream, "fp", None)
                raw = getattr(fp, "raw", None)
                sock = getattr(raw, "_sock", None)
                if sock is not None:
                    sock.shutdown(socket_module.SHUT_RDWR)
            except OSError:
                pass
            try:
                stream.close()
            except OSError:
                pass

    def sse_connected_at(self) -> datetime | None:
        with self._state_lock:
            return self._last_sse_connect

    def set_sse_connected(self, connected: bool) -> None:
        with self._state_lock:
            self._sse_connected = connected
            if connected:
                self._last_sse_connect = _now()
                self._clear_error_locked("sse")

    def record_sse_event(self, event_type: str) -> None:
        with self._state_lock:
            self._last_sse_event = _now()
        self.telemetry.record_sse_event(event_type)

    def record_error(self, operation: str, error: Exception) -> None:
        with self._state_lock:
            self._mark_failure_locked(operation, str(error))
        self.logger.warning("gfeature operation failed: %s", error)

    def clear_error(self, operation: str) -> None:
        with self._state_lock:
            self._clear_error_locked(operation)

    def _load_cache(self) -> None:
        with self._refresh_lock:
            try:
                request_state = self._cache_state
                cached = load_cache(self.config, self._trusted_keys, request_state)
                self._sync_cache_state()
                if request_state != self._cache_state:
                    return
            except Exception as error:
                self.logger.warning("gfeature cache load failed: %s", error)
                return
            if cached is None or cached[0].revision <= self._empty_floor:
                return
            snapshot, modified_at = cached
            with self._state_lock:
                if self._snapshot is not None and self._snapshot.revision >= snapshot.revision:
                    return
            self._guard_snapshot(snapshot)
            self._sync_cache_state()
            if request_state != self._cache_state:
                return
            with self._state_lock:
                if self._snapshot is not None and self._snapshot.revision >= snapshot.revision:
                    return
                self._snapshot = snapshot
                self._loaded_at = modified_at
                self._source = SnapshotSource.CACHE

    def _fetch_snapshot(self, emit_events: bool) -> None:
        self._sync_cache_state()
        request_state = self._cache_state
        current = self.current_snapshot()
        headers: dict[str, str] = {}
        if current is not None and current.etag:
            headers["If-None-Match"] = current.etag
        response = self.transport.request_json(
            "GET",
            self.config.runtime_url("/snapshot") if self.config.client_token else
            f"{self.config.endpoint}/api/v1/runtime/projects/{self.quoted_project}"
            f"/environments/{self.quoted_environment}/snapshot",
            extra_headers=headers,
            snapshot=True,
        )
        if self._closed:
            raise RuntimeError("provider is shut down")
        self._sync_cache_state()
        if request_state != self._cache_state:
            raise RuntimeError("snapshot request superseded by cache invalidation")
        response_etag = response.headers.get("ETag")
        if response.status == 304:
            if current is None or not current.etag or (
                response_etag and _tag_for_weak_comparison(response_etag) != _tag_for_weak_comparison(current.etag)
            ):
                raise RuntimeError("snapshot endpoint returned 304 without a matching conditional request")
            self._mark_refresh_success(current.revision, SnapshotSource.ENDPOINT, emit_events)
            return
        if response.status != 200:
            if response.status == 404:
                revision = _empty_view_revision(response.body)
                if revision:
                    self._apply_empty_view(revision, current, emit_events)
                    return
            if response.status < 500 and response.status not in (408, 429):
                self._invalidate_snapshot()
            raise RuntimeError(f"snapshot endpoint returned HTTP {response.status}")
        snapshot = Snapshot.from_json(response.body)
        snapshot._verify_delivered_integrity(self._trusted_keys, self.config.require_signed_snapshots)
        self._verify_scope(snapshot)
        if response_etag and _tag_for_weak_comparison(response_etag) != _tag_for_weak_comparison(snapshot.etag):
            raise RuntimeError("snapshot response ETag does not match the snapshot document")
        if snapshot.revision <= self._empty_floor:
            raise RuntimeError(
                f"snapshot revision {snapshot.revision} is at or below empty-view revision {self._empty_floor}"
            )
        if current is not None and snapshot.revision < current.revision:
            raise RuntimeError(
                f"snapshot revision regressed from {current.revision} to {snapshot.revision}"
            )
        if (
            current is not None
            and snapshot.revision == current.revision
            and not same_revision(current, snapshot)
        ):
            raise RuntimeError(
                f"snapshot revision {snapshot.revision} changed immutable content"
            )
        self._guard_snapshot(snapshot)
        self._sync_cache_state()
        if request_state != self._cache_state:
            raise RuntimeError("snapshot request superseded by cache invalidation")
        with self._state_lock:
            previous = self._snapshot
            recovering = self._stale or self._empty or (self._initialized and previous is None)
            was_empty = self._empty
            self._snapshot = snapshot
            self._empty = False
            self._loaded_at = _now()
            self._last_refresh = _now()
            self._stale = False
            self._source = SnapshotSource.ENDPOINT
            self._authority_sequence += 1
            self._clear_error_locked("refresh")
        if emit_events and recovering:
            self._events.ready(snapshot.revision)
        if emit_events and was_empty:
            self._events.changed(sorted(snapshot.data["flags"]), snapshot.revision)
        elif (
            emit_events
            and previous is not None
            and previous.revision != snapshot.revision
        ):
            self._events.changed(changed_flag_keys(previous, snapshot), snapshot.revision)
        try:
            save_cache(self.config, snapshot, self._trusted_keys, request_state)
        except Exception as error:
            self.logger.warning("gfeature cache write failed: %s", error)

    def _mark_refresh_success(
        self, revision: int, source: SnapshotSource, emit_events: bool
    ) -> None:
        with self._state_lock:
            was_stale = self._stale
            self._last_refresh = _now()
            self._stale = False
            self._source = source
            self._authority_sequence += 1
            self._clear_error_locked("refresh")
        if emit_events and was_stale:
            self._events.ready(revision)

    def _sync_cache_state(self) -> None:
        if self.config.cache_dir is None:
            return
        with self._state_lock:
            try:
                next_state = cache_state(self.config)
                previous = self._cache_state
                if next_state == previous:
                    return
                if next_state.empty_revision < previous.empty_revision or (previous.epoch and not next_state.epoch):
                    raise ValueError("snapshot cache invalidation disappeared")
                if (
                    next_state.epoch != previous.epoch
                    or self._empty
                    or self._snapshot is not None and self._snapshot.revision <= next_state.empty_revision
                ):
                    self._clear_snapshot()
                self._cache_state = next_state
                self._empty_floor = max(self._empty_floor, next_state.empty_revision)
            except (OSError, ValueError):
                self._clear_snapshot()
                raise

    def _clear_snapshot(self) -> None:
        self._snapshot = None
        self._empty = False
        self._stale = False
        self._source = SnapshotSource.NONE
        self._loaded_at = None
        self._last_refresh = None

    def _invalidate_snapshot(self, revision: int = 0) -> None:
        with self._state_lock:
            self._clear_snapshot()
            self._empty_floor = max(self._empty_floor, revision)
        state = persist_invalidation(self.config, self._cache_state, revision)
        with self._state_lock:
            self._cache_state = state

    def _apply_empty_view(
        self, revision: int, current: Snapshot | None, emit_events: bool,
    ) -> None:
        if revision < self._empty_floor or (current is not None and revision <= current.revision):
            raise RuntimeError("VIEW_EMPTY revision is older than or conflicts with an applied revision")
        with self._state_lock:
            recovering = self._stale or (self._initialized and not self._empty and current is None)
        self._invalidate_snapshot(revision)
        with self._state_lock:
            self._empty = True
        self._mark_refresh_success(revision, SnapshotSource.ENDPOINT, False)
        if emit_events and recovering:
            self._events.ready(revision)
        if emit_events and current is not None:
            self._events.changed(sorted(current.data["flags"]), revision)

    def _mark_refresh_failure(self, error: Exception, emit_events: bool) -> None:
        with self._state_lock:
            had_snapshot = self._snapshot is not None
            was_stale = self._stale
            self._stale = had_snapshot
            self._mark_failure_locked("refresh", str(error))
        self.logger.warning("gfeature snapshot refresh failed: %s", error)
        if emit_events and had_snapshot and not was_stale:
            self._events.stale(str(error))
        elif emit_events and not had_snapshot:
            self._events.error(str(error))

    def _mark_failure_locked(self, operation: str, message: str) -> None:
        self._last_error = message
        self._last_error_at = _now()
        self._last_error_operation = operation

    def _clear_error_locked(self, operation: str) -> None:
        if self._last_error_operation == operation:
            self._last_error = ""
            self._last_error_at = None
            self._last_error_operation = ""

    def _verify_scope(self, snapshot: Snapshot) -> None:
        if not self.config.matches_snapshot_scope(snapshot.project, snapshot.environment):
            raise ValueError(
                f"snapshot scope mismatch (project {snapshot.project!r}, environment {snapshot.environment!r})"
            )

    def _guard_snapshot(self, snapshot: Snapshot) -> None:
        guard = self.config.snapshot_revision_guard
        if guard is None:
            return
        try:
            guard.check_and_advance(checkpoint_for_snapshot(snapshot))
        except Exception as error:
            raise RuntimeError(
                f"snapshot revision guard rejected checkpoint: {error}"
            ) from error


def _empty_view_revision(body: bytes) -> int:
    if len(body) > 4096:
        return 0
    try:
        parsed = loads(body)
    except ValueError:
        return 0
    if isinstance(parsed, dict) and parsed.get("errorCode") == "VIEW_EMPTY":
        metadata = parsed.get("metadata")
        revision = metadata.get("revision") if isinstance(metadata, dict) else None
        if type(revision) is int and 0 < revision < 2**53:
            return revision
    return 0


def _now() -> datetime:
    return datetime.now(timezone.utc)
