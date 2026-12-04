from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode, ProviderNotReadyError

from metrics_fixture import make_provider
from gfeature import Config, GFeatureProvider
from gfeature import runtime as snapshot_runtime
from gfeature.cache import cache_state, load_cache, persist_invalidation
from gfeature.integrity import seal_snapshot
from gfeature.sse import consume_sse
from gfeature.transport import Response


class SnapshotEndpoint:
    def __init__(self, cache_dir: Path) -> None:
        self.seed = json.loads(
            (Path(__file__).parents[1] / "testdata/evaluator-v1/vectors.json").read_text()
        )["snapshot"]
        self.config = Config(
            endpoint="https://center.example",
            project=self.seed["project"],
            environment=self.seed["environment"],
            api_key="test-token",
            cache_dir=cache_dir,
            disable_sse=True,
            refresh_interval=3600,
        )
        self.conditional: dict[str, str] = {}
        self.snapshot(1)

    def provider(self, monkeypatch: pytest.MonkeyPatch) -> GFeatureProvider:
        provider = make_provider(self.config)
        monkeypatch.setattr(provider._runtime.transport, "request_json", self.request)
        return provider

    def request(
        self, method: str, url: str, *, extra_headers: dict[str, str], snapshot: bool,
    ) -> Response:
        assert method == "GET" and url.endswith("/snapshot") and snapshot
        self.conditional = extra_headers
        return self.response

    def snapshot(self, revision: int) -> None:
        snapshot = {**self.seed, "revision": revision, "etag": f'"snapshot-{revision}"'}
        self.reply(200, seal_snapshot(snapshot))

    def reply(self, status: int, body: dict[str, Any]) -> None:
        self.response = Response(status, {}, json.dumps(body).encode())


@pytest.mark.parametrize(("status", "code"), [(401, "UNAUTHENTICATED"), (403, "FORBIDDEN")])
def test_revocation_disables_memory_and_restart_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, code: str,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())
    try:
        assert live.resolve_integer_details("disabled", 99).value == 0
        endpoint.reply(429, {})
        with pytest.raises(RuntimeError, match="429"):
            live.refresh()
        assert live.resolve_integer_details("disabled", 99).value == 0

        endpoint.reply(status, {"errorCode": code})
        with pytest.raises(RuntimeError, match=str(status)):
            live.refresh()
        assert live.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
        assert load_cache(live._runtime.config, endpoint.config.trusted_signing_keys) is None

        endpoint.reply(503, {})
        offline = endpoint.provider(monkeypatch)
        try:
            with pytest.raises(ProviderNotReadyError, match="503"):
                offline.initialize(EvaluationContext())
        finally:
            offline.shutdown()

        endpoint.snapshot(1)
        live.refresh()
        assert "If-None-Match" not in endpoint.conditional
        assert live.resolve_integer_details("disabled", 99).value == 0
    finally:
        live.shutdown()


def test_empty_view_survives_restart_and_blocks_older_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())
    try:
        endpoint.reply(404, {"errorCode": "VIEW_EMPTY", "metadata": {"revision": 2}})
        live.refresh()
        assert live.diagnostics().revision == 2
        assert live.resolve_integer_details("disabled", 99).error_code is ErrorCode.FLAG_NOT_FOUND
        assert load_cache(live._runtime.config, endpoint.config.trusted_signing_keys) is None
    finally:
        live.shutdown()

    restarted = endpoint.provider(monkeypatch)
    try:
        endpoint.snapshot(2)
        with pytest.raises(ProviderNotReadyError, match="empty-view revision 2"):
            restarted.initialize(EvaluationContext())
        endpoint.reply(404, {"errorCode": "VIEW_EMPTY", "metadata": {"revision": 2}})
        restarted.initialize(EvaluationContext())
        endpoint.snapshot(3)
        restarted.refresh()
        assert "If-None-Match" not in endpoint.conditional
        assert restarted.resolve_integer_details("disabled", 99).value == 0
    finally:
        restarted.shutdown()


def test_sse_authorization_failure_invalidates_the_current_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    provider = endpoint.provider(monkeypatch)
    provider.initialize(EvaluationContext())

    def denied(url: str, *_: Any) -> None:
        raise HTTPError(url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(provider._runtime.transport, "open_stream", denied)
    try:
        with pytest.raises(HTTPError, match="403"):
            consume_sse(provider._runtime)
        assert provider.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
        assert load_cache(provider._runtime.config, endpoint.config.trusted_signing_keys) is None
    finally:
        provider.shutdown()


def test_concurrent_cache_invalidation_rejects_an_in_flight_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    provider = endpoint.provider(monkeypatch)
    provider.initialize(EvaluationContext())
    config = provider._runtime.config

    def response_after_invalidation(*_: Any, **__: Any) -> Response:
        persist_invalidation(config, cache_state(config))
        return endpoint.response

    monkeypatch.setattr(provider._runtime.transport, "request_json", response_after_invalidation)
    try:
        endpoint.snapshot(2)
        with pytest.raises(RuntimeError, match="superseded"):
            provider.refresh()
        assert provider.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
        assert load_cache(config, config.trusted_signing_keys) is None
    finally:
        provider.shutdown()


def test_evaluation_sees_cache_invalidation_before_another_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())
    try:
        config = live._runtime.config
        persist_invalidation(config, cache_state(config))
        assert live.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
    finally:
        live.shutdown()


def test_late_sse_denial_does_not_clear_a_newer_authoritative_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())
    try:
        handshake = live._runtime.cache_state_for_stream()
        endpoint.reply(304, {})
        live.refresh()
        live._runtime.reject_stream_authorization(handshake, 403)
        assert live.resolve_integer_details("disabled", 99).value == 0
    finally:
        live.shutdown()


@pytest.mark.parametrize("status", [403, 404])
def test_unusable_error_body_does_not_hide_http_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())
    transport = live._runtime.transport
    reads: list[int] = []

    class FailedBody(BytesIO):
        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            raise TimeoutError

    class FailingOpener:
        def open(self, request: Any, **_: Any) -> None:
            raise HTTPError(request.full_url, status, "error", {}, FailedBody())

    monkeypatch.setattr(transport, "request_json", type(transport).request_json.__get__(transport))
    monkeypatch.setattr(transport, "_opener", FailingOpener())
    try:
        with pytest.raises(RuntimeError, match=str(status)):
            live.refresh()
        assert bool(reads) is (status == 404)
        assert live.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
    finally:
        live.shutdown()


def test_empty_revision_is_retained_when_its_marker_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = SnapshotEndpoint(tmp_path)
    live = endpoint.provider(monkeypatch)
    live.initialize(EvaluationContext())

    def fail_write(*_: Any) -> None:
        raise OSError("cache cannot be written")

    try:
        endpoint.reply(404, {"errorCode": "VIEW_EMPTY", "metadata": {"revision": 2}})
        with monkeypatch.context() as cache_fault:
            cache_fault.setattr(snapshot_runtime, "persist_invalidation", fail_write)
            with pytest.raises(OSError, match="cannot be written"):
                live.refresh()
        endpoint.snapshot(2)
        with pytest.raises(RuntimeError, match="empty-view revision 2"):
            live.refresh()
        assert live.resolve_integer_details("disabled", 99).error_code is ErrorCode.PROVIDER_NOT_READY
    finally:
        live.shutdown()
