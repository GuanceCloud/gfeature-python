from __future__ import annotations

from dataclasses import replace
import copy
import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode, ProviderNotReadyError

from gfeature.integrity import seal_snapshot
from gfeature import (
    Config,
    GFeatureProvider,
    ProviderState,
    SnapshotSource,
    TelemetryConfig,
)
from gfeature.sse import consume_sse
from gfeature.transport import Transport

ROOT = Path(__file__).parents[1]


def test_sse_event_limit_counts_empty_data_lines() -> None:
    response = BytesIO(b"data:\n" * 1_025)
    runtime = SimpleNamespace(
        config=SimpleNamespace(
            endpoint="https://flags.example.test", client_token="", max_sse_event_bytes=1_024
        ),
        cache_state_for_stream=lambda: None,
        quoted_project="demo",
        quoted_environment="test",
        stopping=False,
        transport=SimpleNamespace(open_stream=lambda *_: response),
        current_snapshot=lambda: None,
        set_stream=lambda _: None,
        set_sse_connected=lambda _: None,
    )
    with pytest.raises(ValueError, match="SSE event exceeds"):
        consume_sse(runtime)


def test_custom_opener_cannot_follow_redirects_with_authorization() -> None:
    received: list[str | None] = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            received.append(self.headers.get("X-Token"))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    origin = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    for server in (target, origin):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        config = Config(
            project="conformance", environment="test",
            endpoint=f"http://127.0.0.1:{origin.server_port}", api_key="secret",
            http_opener=urllib.request.build_opener(), telemetry=TelemetryConfig(disabled=True),
        )
        assert Transport(config).request_json("GET", config.endpoint).status == 302
        assert received == []
    finally:
        for server in (origin, target):
            server.shutdown()
            server.server_close()


def test_sse_open_finishing_after_stop_cannot_register_stream() -> None:
    started = threading.Event()
    release = threading.Event()
    stop = threading.Event()
    response = BytesIO(b"data: ignored\n\n")
    streams: list[Any] = []
    connections: list[bool] = []

    def open_stream(*_: Any) -> BytesIO:
        started.set()
        release.wait(2)
        return response

    runtime = SimpleNamespace(
        config=SimpleNamespace(endpoint="https://flags.example.test", client_token="", max_sse_event_bytes=1_024),
        cache_state_for_stream=lambda: None,
        quoted_project="demo", quoted_environment="test", stopping=False,
        transport=SimpleNamespace(open_stream=open_stream), current_snapshot=lambda: None,
        set_stream=streams.append, set_sse_connected=connections.append,
    )
    worker = threading.Thread(target=consume_sse, args=(runtime, stop.is_set))
    worker.start()
    assert started.wait(1)
    stop.set()
    release.set()
    worker.join(1)
    assert not worker.is_alive()
    assert streams == []
    assert connections == []
    assert response.closed


def test_shutdown_before_initialize_is_terminal() -> None:
    provider = GFeatureProvider(Config(
        project="conformance", environment="test", initial_snapshot=_snapshot(1, "snapshot-1", 1),
        telemetry=TelemetryConfig(disabled=True),
    ))
    provider.shutdown()
    with pytest.raises(ProviderNotReadyError, match="shut down"):
        provider.initialize(EvaluationContext())


def test_future_cache_timestamp_fails_closed(tmp_path: Path) -> None:
    cache = tmp_path / "conformance-test.json"
    cache.write_text(json.dumps(seal_snapshot(_snapshot(1, "snapshot-1", 1))))
    future = time.time() + 60
    os.utime(cache, (future, future))
    provider = GFeatureProvider(
        Config(
            project="conformance",
            environment="test",
            cache_dir=tmp_path,
            telemetry=TelemetryConfig(disabled=True),
        )
    )
    try:
        provider.initialize(EvaluationContext())
        details = provider.resolve_integer_details("disabled", 99)
        assert details.value == 99
        assert details.error_code is ErrorCode.GENERAL
    finally:
        provider.shutdown()


def test_generated_time_prevents_fresh_cache_mtime_extending_stale_use(
    tmp_path: Path,
) -> None:
    cached = _snapshot(1, "snapshot-1", 1)
    cached["generatedAt"] = "2000-01-01T00:00:00Z"
    (tmp_path / "conformance-test.json").write_text(json.dumps(seal_snapshot(cached)))
    provider = GFeatureProvider(Config(
        project="conformance", environment="test", cache_dir=tmp_path,
        max_stale=1, telemetry=TelemetryConfig(disabled=True),
    ))
    try:
        provider.initialize(EvaluationContext())
        details = provider.resolve_integer_details("disabled", 99)
        assert details.value == 99
        assert details.error_code is ErrorCode.GENERAL
    finally:
        provider.shutdown()


def test_malformed_sse_revision_types_never_trigger_refresh() -> None:
    response = BytesIO(b'event: snapshot\ndata: {"revision":"2"}\n\n')
    refreshes = 0

    def refresh() -> None:
        nonlocal refreshes
        refreshes += 1

    runtime = SimpleNamespace(
        config=SimpleNamespace(
            endpoint="https://flags.example.test", client_token="", max_sse_event_bytes=1_024
        ),
        cache_state_for_stream=lambda: None,
        quoted_project="demo",
        quoted_environment="test",
        stopping=False,
        transport=SimpleNamespace(open_stream=lambda *_: response),
        current_snapshot=lambda: None,
        set_stream=lambda _: None,
        set_sse_connected=lambda _: None,
        record_sse_event=lambda _: None,
        refresh=refresh,
        logger=SimpleNamespace(warning=lambda *_: None),
    )
    with pytest.raises(RuntimeError, match="SSE stream closed"):
        consume_sse(runtime)
    assert refreshes == 0


def test_sse_refresh_cache_and_revision_immutability(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "snapshot": _snapshot(1, "snapshot-1", 1),
        "last_event_id": None,
        "sent": False,
        "requests": 0,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.endswith("/snapshot"):
                state["requests"] += 1
                self._write_json(seal_snapshot(state["snapshot"]))
                return
            if self.path.endswith("/events"):
                state["last_event_id"] = state["last_event_id"] or self.headers.get(
                    "Last-Event-ID"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if not state["sent"]:
                    state["sent"] = True
                    state["snapshot"] = _snapshot(2, "snapshot-2", 2)
                    del state["snapshot"]["flags"]["rollout"]
                    self.wfile.write(
                        b'id: 2\nevent: snapshot\ndata: {"revision":2,"etag":"snapshot-2"}\n\n'
                    )
                    self.wfile.flush()
                return
            self.send_error(404)

        def _write_json(self, value: Any) -> None:
            payload = json.dumps(value, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = GFeatureProvider(_config(server, tmp_path, disable_sse=False))
    try:
        provider.initialize(EvaluationContext())
        _await(lambda: provider.diagnostics().revision == 2)
        assert state["last_event_id"] == "1"
        assert state["requests"] >= 2
        assert provider.resolve_integer_details("disabled", 99).value == 2

        state["snapshot"] = _snapshot(2, "changed-etag", 3)
        with pytest.raises(RuntimeError):
            provider.refresh()
        assert provider.diagnostics().state is ProviderState.STALE
        assert provider.diagnostics().revision == 2
    finally:
        provider.shutdown()
        server.shutdown()
        server.server_close()

    config = _config(server, tmp_path, disable_sse=True)
    cached = GFeatureProvider(config)
    try:
        cached.initialize(EvaluationContext())
        assert cached.diagnostics().state is ProviderState.STALE
        assert cached.diagnostics().snapshot_source is SnapshotSource.CACHE
        assert cached.resolve_integer_details("disabled", 99).reason == "STALE"
        removed = cached.resolve_boolean_details("rollout", False, EvaluationContext(targeting_key="user-3"))
        assert (removed.value, removed.variant, removed.reason, removed.error_code) == (
            False, None, "ERROR", ErrorCode.FLAG_NOT_FOUND
        )
    finally:
        cached.shutdown()
    for other_config in (replace(config, endpoint=config.endpoint + "/other"), replace(config, api_key="other")):
        other = GFeatureProvider(other_config)
        try:
            with pytest.raises(ProviderNotReadyError):
                other.initialize(EvaluationContext())
        finally:
            other.shutdown()


def _snapshot(revision: int, etag: str, value: int) -> dict[str, Any]:
    source = json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )["snapshot"]
    snapshot = copy.deepcopy(source)
    snapshot["revision"] = revision
    snapshot["etag"] = etag
    snapshot["flags"]["disabled"]["offVariant"] = "one"
    snapshot["flags"]["disabled"]["variants"]["one"] = value
    return snapshot


def _config(
    server: ThreadingHTTPServer, cache_dir: Path, disable_sse: bool
) -> Config:
    return Config(
        endpoint=f"http://127.0.0.1:{server.server_port}",
        project="conformance",
        environment="test",
        cache_dir=cache_dir,
        disable_sse=disable_sse,
        refresh_interval=3600,
        timeout=1,
        retry_initial=0.02,
        retry_max=0.1,
        jitter_ratio=0,
        telemetry=TelemetryConfig(disabled=True),
    )


def _await(condition: Any, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()
