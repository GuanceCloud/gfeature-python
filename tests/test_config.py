from __future__ import annotations

import threading
import urllib.error
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest

from gfeature import Config, load_config_from_env
from gfeature.transport import Transport, _bounded_read


def test_environment_durations_use_common_units(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GFEATURE_ENDPOINT", "https://flags.example.test")
    monkeypatch.setenv("GFEATURE_PROJECT", "demo")
    monkeypatch.setenv("GFEATURE_ENVIRONMENT", "test")
    monkeypatch.setenv("GFEATURE_MODE", "")
    monkeypatch.setenv("GFEATURE_REFRESH_INTERVAL", "1.5m")
    monkeypatch.setenv("GFEATURE_TIMEOUT", "500ms")
    monkeypatch.setenv("GFEATURE_MAX_STALE", "6h")
    monkeypatch.setenv("GFEATURE_RETRY_INITIAL", "250ms")
    monkeypatch.setenv("GFEATURE_RETRY_MAX", "30s")

    config = load_config_from_env()

    assert config.refresh_interval == 90
    assert config.timeout == 0.5
    assert config.max_stale == 21600
    assert config.retry_initial == 0.25
    assert config.retry_max == 30


def test_environment_rejects_invalid_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GFEATURE_ENDPOINT", "https://flags.example.test")
    monkeypatch.setenv("GFEATURE_PROJECT", "demo")
    monkeypatch.setenv("GFEATURE_ENVIRONMENT", "test")
    monkeypatch.setenv("GFEATURE_TIMEOUT", "tomorrow")

    with pytest.raises(ValueError, match="invalid duration"):
        load_config_from_env()


def test_config_rejects_embedded_endpoint_credentials() -> None:
    with pytest.raises(ValueError, match="without credentials"):
        Config(
            endpoint="https://user:secret@flags.example.test",
            project="demo",
            environment="test",
        )


def test_bounded_read_collects_short_network_reads() -> None:
    class ShortStream:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def read(self, size: int) -> bytes:
            chunk = self.payload[: min(size, 3)]
            self.payload = self.payload[len(chunk) :]
            return chunk

    assert _bounded_read(ShortStream(b'{"ready":true}'), 32) == b'{"ready":true}'


def test_bounded_read_rejects_chunked_oversize_response() -> None:
    class ShortStream:
        def __init__(self) -> None:
            self.remaining = b"123456"

        def read(self, size: int) -> bytes:
            chunk = self.remaining[: min(size, 2)]
            self.remaining = self.remaining[len(chunk) :]
            return chunk

    with pytest.raises(ValueError, match="response exceeds 5 bytes"):
        _bounded_read(ShortStream(), 5)


def test_sse_uses_request_timeout_for_connect_and_long_timeout_after_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_timeouts: list[float] = []
    read_timeouts: list[float] = []
    response = BytesIO()
    response.fp = SimpleNamespace(  # type: ignore[attr-defined]
        raw=SimpleNamespace(
            _sock=SimpleNamespace(settimeout=read_timeouts.append)
        )
    )
    transport = Transport(Config(
        endpoint="https://flags.example.test",
        project="demo",
        environment="test",
        timeout=0.25,
    ))

    def open_stream(_: Any, timeout: float) -> BytesIO:
        connect_timeouts.append(timeout)
        return response

    monkeypatch.setattr(transport._opener, "open", open_stream)
    assert transport.open_stream("https://flags.example.test/events") is response
    assert connect_timeouts == [0.25]
    assert read_timeouts == [60.0]


def test_json_http_error_body_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    body = BytesIO(b'{"error":"unavailable"}')
    error = urllib.error.HTTPError(
        "https://flags.example.test/snapshot", 503, "unavailable", Message(), body
    )
    transport = Transport(Config(
        endpoint="https://flags.example.test",
        project="demo",
        environment="test",
    ))

    def fail(_: Any, timeout: float) -> Any:
        raise error

    monkeypatch.setattr(transport._opener, "open", fail)
    response = transport.request_json(
        "GET", "https://flags.example.test/snapshot"
    )

    assert response.status == 503
    assert response.body == b'{"error":"unavailable"}'
    assert body.closed


def test_sse_http_error_body_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    body = BytesIO(b"unavailable")
    error = urllib.error.HTTPError(
        "https://flags.example.test/events", 503, "unavailable", Message(), body
    )
    transport = Transport(Config(
        endpoint="https://flags.example.test",
        project="demo",
        environment="test",
    ))

    def fail(_: Any, timeout: float) -> Any:
        raise error

    monkeypatch.setattr(transport._opener, "open", fail)
    with pytest.raises(urllib.error.HTTPError):
        transport.open_stream("https://flags.example.test/events")

    assert body.closed


def test_sse_non_success_response_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = BytesIO()
    response.status = 503  # type: ignore[attr-defined]
    transport = Transport(Config(
        endpoint="https://flags.example.test",
        project="demo",
        environment="test",
    ))
    monkeypatch.setattr(transport._opener, "open", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError, match="SSE endpoint returned HTTP 503"):
        transport.open_stream("https://flags.example.test/events")

    assert response.closed


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout", float("nan")),
        ("retry_max", float("inf")),
        ("jitter_ratio", float("nan")),
        ("max_payload_bytes", 1024.5),
    ],
)
def test_config_rejects_non_finite_or_fractional_limits(
    field: str, value: float
) -> None:
    arguments = {
        "endpoint": "https://flags.example.test",
        "project": "demo",
        "environment": "test",
        field: value,
    }
    with pytest.raises(ValueError):
        Config(**arguments)  # type: ignore[arg-type]


def test_default_transport_never_follows_redirects() -> None:
    target_headers: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{self.server.server_port}/target"
                )
                self.end_headers()
                return
            target_headers.append(self.headers.get("X-Token"))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        response = Transport(
            Config(
                endpoint=endpoint,
                project="demo",
                environment="test",
                api_key="secret",
            )
        ).request_json("GET", f"{endpoint}/redirect")
        assert response.status == 302
        assert target_headers == []
    finally:
        server.shutdown()
        server.server_close()
