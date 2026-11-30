from __future__ import annotations

from datetime import datetime, timezone
from io import StringIO
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError

from .jsonutil import loads

if TYPE_CHECKING:
    from .runtime import SnapshotRuntime


def consume_sse(
    runtime: SnapshotRuntime, should_stop: Callable[[], bool] | None = None
) -> datetime:
    def stopped() -> bool:
        return runtime.stopping or (
            should_stop() if should_stop is not None else False
        )

    state = runtime.cache_state_for_stream()
    snapshot = runtime.current_snapshot()
    headers = {"Accept": "text/event-stream"}
    if snapshot is not None:
        headers["Last-Event-ID"] = str(snapshot.revision)
    try:
        response = runtime.transport.open_stream(
            runtime.config.runtime_url("/events") if runtime.config.client_token else
            f"{runtime.config.endpoint}/api/v1/runtime/projects/"
            f"{runtime.quoted_project}/environments/{runtime.quoted_environment}/events",
            headers,
        )
    except HTTPError as error:
        if error.code in (401, 403) and not stopped():
            runtime.reject_stream_authorization(state, error.code)
        raise
    if stopped():
        response.close()
        return datetime.now(timezone.utc)
    runtime.set_stream(response)
    connected_at = datetime.now(timezone.utc)
    runtime.set_sse_connected(True)
    event_type = ""
    data = StringIO()
    has_data = False
    data_bytes = 0
    try:
        while not stopped():
            line_bytes = response.readline(runtime.config.max_sse_event_bytes + 1)
            if len(line_bytes) > runtime.config.max_sse_event_bytes:
                raise ValueError("SSE event exceeds configured limit")
            if not line_bytes:
                raise RuntimeError("SSE stream closed")
            line = line_bytes.decode("utf-8").rstrip("\r\n")
            if not line:
                _dispatch(runtime, event_type, data.getvalue())
                event_type = ""
                data = StringIO()
                has_data = False
                data_bytes = 0
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                event_type = value
            elif field == "data":
                data_bytes += len(value.encode()) + 1
                if data_bytes > runtime.config.max_sse_event_bytes:
                    raise ValueError("SSE event exceeds configured limit")
                if has_data:
                    data.write("\n")
                data.write(value)
                has_data = True
    finally:
        runtime.set_sse_connected(False)
        runtime.set_stream(None)
        response.close()
    return connected_at


def _dispatch(runtime: SnapshotRuntime, event_type: str, data: str) -> None:
    if not data:
        return
    runtime.record_sse_event(event_type)
    if event_type != "snapshot":
        return
    try:
        event: Any = loads(data)
        if not isinstance(event, dict):
            raise ValueError("event must be an object")
        revision = event.get("revision")
        etag = event.get("etag", "")
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 1
            or not isinstance(etag, str)
        ):
            raise ValueError("event revision or etag is invalid")
    except (ValueError, TypeError, KeyError):
        runtime.logger.warning("gfeature ignored malformed SSE event")
        return
    current = runtime.current_snapshot()
    if current is not None:
        if revision < current.revision:
            return
        if revision == current.revision and (not etag or etag == current.etag):
            return
    runtime.refresh()
