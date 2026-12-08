from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from openfeature import api
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from metrics_fixture import make_provider
from gfeature.integrity import seal_snapshot
from gfeature import (
    Config,
    GFeatureProvider,
    Mode,
    ProviderState,
    TelemetryConfig,
)

from gfeature.ofrep import evaluation_context


def test_native_dates_match_utc_targeting_strings() -> None:
    literal = "2026-01-01T08:00:00.120+08:00"
    context = EvaluationContext(attributes={"times": [
        datetime.fromisoformat("2026-01-01T00:00:00+00:00"), datetime.fromisoformat(literal), literal,
    ]})
    assert evaluation_context(context)["times"] == ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00.12Z", literal]


ROOT = Path(__file__).parents[1]


def _snapshot() -> dict:
    return json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )["snapshot"]


def test_provider_resolves_all_openfeature_types() -> None:
    snapshot = _snapshot()
    snapshot["flags"]["text"] = {
        "key": "text",
        "type": "string",
        "enabled": True,
        "offVariant": "value",
        "variants": {"value": "hello"},
    }
    snapshot["flags"]["object"] = {
        "key": "object",
        "type": "object",
        "enabled": True,
        "offVariant": "value",
        "variants": {"value": {"answer": 42}},
    }
    provider = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=snapshot,
        )
    )
    before_init = provider.resolve_boolean_details("rollout", False)
    assert before_init.error_code is ErrorCode.PROVIDER_NOT_READY
    provider.initialize(EvaluationContext())
    assert provider.resolve_boolean_details("rollout", False).value in (True, False)
    assert provider.resolve_string_details("text", "fallback").value == "hello"
    assert provider.resolve_integer_details("disabled", 99).value == 0
    assert provider.resolve_integer_details("disabled", 1 << 60).value == 0
    assert provider.resolve_float_details("disabled", 99.0).value == 0.0
    first_object = provider.resolve_object_details("object", {}).value
    assert first_object == {"answer": 42}
    first_object["answer"] = 7
    assert provider.resolve_object_details("object", {}).value == {"answer": 42}
    assert provider.diagnostics().state is ProviderState.READY
    provider.shutdown()
    assert provider.diagnostics().state is ProviderState.NOT_READY
    after_shutdown = provider.resolve_boolean_details("rollout", False)
    assert after_shutdown.error_code is ErrorCode.PROVIDER_NOT_READY
    for operation in (
        provider.refresh,
        provider.check_health,
        lambda: provider.update_trusted_signing_keys({}),
    ):
        with pytest.raises(RuntimeError, match="shut down"):
            operation()
    provider.track("closed")
    assert provider.diagnostics().last_error_operation == "track"


def test_non_interoperable_context_values_return_invalid_context() -> None:
    provider = make_provider(
        Config(project="conformance", environment="test", initial_snapshot=_snapshot())
    )
    provider.initialize(EvaluationContext())
    try:
        for value in (float("nan"), float("inf"), 1 << 53):
            details = provider.resolve_boolean_details(
                "rollout", False, EvaluationContext(attributes={"value": value})
            )
            assert details.value is False
            assert details.error_code is ErrorCode.INVALID_CONTEXT

        circular: dict[str, object] = {}
        circular["self"] = circular
        details = provider.resolve_boolean_details(
            "rollout", False, EvaluationContext(attributes={"value": circular})
        )
        assert details.error_code is ErrorCode.INVALID_CONTEXT
        details = provider.resolve_boolean_details(
            "rollout", False, EvaluationContext(attributes={"value": "\ud800"})
        )
        assert details.error_code is ErrorCode.INVALID_CONTEXT

        shared: object = [0]
        for _ in range(17):
            shared = [shared, shared]
        details = provider.resolve_boolean_details(
            "rollout", False, EvaluationContext(attributes={"value": shared})
        )
        assert details.error_code is ErrorCode.INVALID_CONTEXT
        assert "JSON node budget 100000" in (details.error_message or "")
    finally:
        provider.shutdown()


def test_remote_ofrep_health_and_dynamic_token() -> None:
    tokens: list[str] = []
    subjects: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            tokens.append(self.headers.get("X-Token", ""))
            if self.path == "/healthz":
                self.send_response(204)
                self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            tokens.append(self.headers.get("X-Token", ""))
            length = int(self.headers.get("Content-Length", "0"))
            subject = json.loads(self.rfile.read(length))["context"]["targetingKey"]
            subjects.append(subject)
            if len(subjects) == 2:
                self.send_response(503)
                payload = b'{"errorCode":"GENERAL"}'
            else:
                enabled = subject == "user-1"
                self.send_response(200)
                payload = json.dumps({
                    "key": "remote", "value": enabled, "variant": "on" if enabled else "off",
                    "reason": "SPLIT", "metadata": {"revision": 7},
                }).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    calls = 0

    def token_source() -> str:
        nonlocal calls
        calls += 1
        return f"token-{calls}"

    try:
        provider = make_provider(
            Config(
                endpoint=f"http://127.0.0.1:{server.server_port}",
                project="remote",
                environment="test",
                mode=Mode.REMOTE_OFREP,
                token_source=token_source,
            )
        )
        provider.initialize(EvaluationContext())
        details = provider.resolve_boolean_details(
            "remote", False, EvaluationContext(targeting_key="user-1")
        )
        assert details.value is True
        assert details.variant == "on"
        other = EvaluationContext(targeting_key="user-2")
        failed = provider.resolve_boolean_details("remote", False, other)
        assert (failed.value, failed.variant, failed.error_code) == (False, None, ErrorCode.GENERAL)
        recovered = provider.resolve_boolean_details("remote", True, other)
        assert (recovered.value, recovered.variant, recovered.error_code) == (False, "off", None)
        assert subjects == ["user-1", "user-2", "user-2"]
        assert tokens == ["token-1", "token-2", "token-3", "token-4"]
        provider.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_shutdown_waits_for_in_flight_startup_health_check() -> None:
    health_started = threading.Event()
    release_health = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            health_started.set()
            release_health.wait(2)
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = make_provider(Config(
        endpoint=f"http://127.0.0.1:{server.server_port}",
        project="remote", environment="test", mode=Mode.REMOTE_OFREP,

    ))
    failures: list[BaseException] = []
    closed = threading.Event()

    def initialize() -> None:
        try:
            provider.initialize(EvaluationContext())
        except BaseException as error:
            failures.append(error)

    def shutdown() -> None:
        provider.shutdown()
        closed.set()

    initializing = threading.Thread(target=initialize)
    closing = threading.Thread(target=shutdown)
    try:
        initializing.start()
        assert health_started.wait(1)
        closing.start()
        assert not closed.wait(0.1)
        release_health.set()
        initializing.join(2)
        closing.join(2)
        assert not initializing.is_alive()
        assert not closing.is_alive()
        assert failures == []
        assert closed.is_set()
    finally:
        release_health.set()
        provider.shutdown()
        server.shutdown()
        server.server_close()


def test_shutdown_waits_for_in_flight_refresh() -> None:
    refresh_started = threading.Event()
    release_refresh = threading.Event()
    requests = 0
    payload = json.dumps(seal_snapshot(_snapshot())).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            nonlocal requests
            requests += 1
            if requests > 1:
                refresh_started.set()
                release_refresh.wait(2)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    provider = make_provider(Config(
        endpoint=f"http://127.0.0.1:{server.server_port}",
        project="conformance", environment="test", disable_sse=True,
        refresh_interval=3600,
    ))
    failures: list[BaseException] = []
    closed = threading.Event()

    def refresh() -> None:
        try:
            provider.refresh()
        except BaseException as error:
            failures.append(error)

    def shutdown() -> None:
        provider.shutdown()
        closed.set()

    refreshing = threading.Thread(target=refresh)
    closing = threading.Thread(target=shutdown)
    try:
        provider.initialize(EvaluationContext())
        refreshing.start()
        assert refresh_started.wait(1)
        closing.start()
        assert not closed.wait(0.1)
        release_refresh.set()
        refreshing.join(2)
        closing.join(2)
        assert not refreshing.is_alive()
        assert not closing.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], RuntimeError)
        assert "shut down" in str(failures[0])
        assert closed.is_set()
    finally:
        release_refresh.set()
        provider.shutdown()
        server.shutdown()
        server.server_close()


def test_code_default_uses_caller_default() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            payload = b'{"key":"remote","reason":"DEFAULT"}'
            if self.path.endswith("/missing-value"):
                payload = b'{"key":"missing-value","variant":"B","reason":"SPLIT","metadata":{"gfeature.flag_version":"R5"}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        provider = make_provider(
            Config(
                endpoint=f"http://127.0.0.1:{server.server_port}",
                project="remote",
                environment="test",
                mode=Mode.REMOTE_OFREP,
            )
        )
        provider.initialize(EvaluationContext())
        details = provider.resolve_string_details("remote", "fallback")
        assert details.value == "fallback"
        assert details.error_code is None
        integer = provider.resolve_integer_details("remote", 1 << 60)
        assert integer.value == 1 << 60
        assert integer.error_code is None
        missing = provider.resolve_string_details("missing-value", "fallback")
        assert missing.flag_metadata == {"gfeature.flag_version": "R5"}
        assert (missing.value, missing.variant, missing.error_code) == ("fallback", None, ErrorCode.PARSE_ERROR)
        provider.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_malformed_remote_error_code_fails_closed() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            payload = b'{"key":"remote","value":true,"errorCode":0}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        provider = make_provider(Config(
            endpoint=f"http://127.0.0.1:{server.server_port}",
            project="remote", environment="test", mode=Mode.REMOTE_OFREP,

        ))
        provider.initialize(EvaluationContext())
        details = provider.resolve_boolean_details("remote", False)
        assert details.value is False
        assert details.error_code is ErrorCode.PARSE_ERROR
        provider.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_tracking_treats_explicit_null_targeting_key_as_anonymous() -> None:
    events: list[object] = []
    provider = make_provider(Config(
        project="conformance", environment="test", initial_snapshot=_snapshot(),
        tracking_handler=events.append,
    ))
    try:
        provider.initialize(EvaluationContext())
        provider.track(
            "anonymous",
            EvaluationContext(attributes={"targetingKey": None}),
        )
        assert len(events) == 1
        assert getattr(events[0], "targeting_key") == ""
    finally:
        provider.shutdown()


def test_provider_through_openfeature_api() -> None:
    provider = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=_snapshot(),
        )
    )
    try:
        api.set_provider_and_wait(provider, domain="gfeature-integration")
        client = api.get_client(domain="gfeature-integration")
        assert client.get_boolean_value(
            "rollout", False, EvaluationContext(targeting_key="user-3")
        ) is True
    finally:
        api.shutdown()


def test_injected_otel_provider_remains_application_owned() -> None:
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    snapshot = _snapshot()
    snapshot["flags"]["disabled"]["variants"].update(zero=0.5, safe=42)
    provider = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=snapshot,
            telemetry=TelemetryConfig(tracer_provider=tracer_provider),
        )
    )
    try:
        api.set_provider_and_wait(provider, domain="gfeature-telemetry")
        client = api.get_client(domain="gfeature-telemetry")
        assert client.get_boolean_value(
            "rollout", False, EvaluationContext(targeting_key="user-3")
        ) is True
        assert client.get_integer_value("disabled", 42) == 42
    finally:
        api.shutdown()

    spans = exporter.get_finished_spans()
    evaluation = next(span for span in spans if span.name == "gfeature.evaluate")
    assert evaluation.attributes["gfeature.flag_key"] == "rollout"
    mismatch, = (span for span in spans if span.name == "gfeature.evaluate" and span.attributes["gfeature.flag_key"] == "disabled")
    assert mismatch.attributes["gfeature.fallback_variant"] == "safe"
    assert mismatch.attributes["gfeature.outcome"] == "error"
    assert mismatch.attributes["gfeature.error_code"] == "TYPE_MISMATCH"
    with tracer_provider.get_tracer("application").start_as_current_span(
        "after-provider-shutdown"
    ):
        pass
    assert any(
        span.name == "after-provider-shutdown"
        for span in exporter.get_finished_spans()
    )
    tracer_provider.shutdown()

def test_openfeature_not_ready_counts_each_call_once_with_its_own_default(monkeypatch) -> None:
    exporter = InMemorySpanExporter()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(exporter))
    provider = make_provider(Config(project="conformance", environment="test", initial_snapshot=_snapshot(),
                                    telemetry=TelemetryConfig(tracer_provider=tracer)))
    initializing, release = threading.Event(), threading.Event()
    initialize = provider.initialize

    def delayed(context):
        initializing.set()
        assert release.wait(5)
        initialize(context)

    monkeypatch.setattr(provider, "initialize", delayed)
    try:
        api.set_provider(provider, domain="fallback-short-circuit")
        assert initializing.wait(5)
        client = api.get_client("fallback-short-circuit")
        for value in (False, True):
            details = client.get_boolean_details("rollout", value)
            assert details.error_code == ErrorCode.PROVIDER_NOT_READY
            assert details.value is value
        spans = [s for s in exporter.get_finished_spans() if s.name == "gfeature.evaluate"]
        assert [s.attributes["gfeature.fallback_boolean"] for s in spans] == [False, True]
        assert all(s.attributes["gfeature.error_code"] == "PROVIDER_NOT_READY" for s in spans)
    finally:
        release.set()
        api.shutdown()
        tracer.shutdown()
