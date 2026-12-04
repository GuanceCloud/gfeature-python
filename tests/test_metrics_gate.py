from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ProviderNotReadyError
from gfeature import Config, GFeatureProvider, Mode, TelemetryConfig
from gfeature.resolution import Resolution
from metrics_fixture import make_provider


@pytest.mark.parametrize("mode", list(Mode))
def test_metrics_gate(mode, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    snapshot = json.loads((Path(__file__).parents[1] / "testdata/evaluator-v1/vectors.json").read_text())["snapshot"]
    cfg = Config(project="conformance", environment="test", mode=mode, disable_remote_health_check=True,
                 initial_snapshot=snapshot if mode == Mode.LOCAL_SNAPSHOT else None,
                 endpoint="https://flags.invalid" if mode == Mode.REMOTE_OFREP else "")
    ctx = EvaluationContext(targeting_key="user-3")
    for telemetry in (TelemetryConfig(), TelemetryConfig(disabled=True)):
        provider = GFeatureProvider(replace(cfg, telemetry=telemetry))
        with pytest.raises(ProviderNotReadyError, match="OpenTelemetry Metrics"):
            provider.initialize(ctx)
        assert provider.resolve_boolean_details("rollout", False, ctx).error_code == "PROVIDER_NOT_READY"
        provider.shutdown()

    provider = make_provider(cfg)
    provider.initialize(ctx)
    target = provider._runtime if mode == Mode.LOCAL_SNAPSHOT else provider._ofrep
    method = "evaluate"
    with patch.object(target, method, return_value=Resolution(True, reason="STATIC")) as dispatch:
        assert provider.resolve_boolean_details("rollout", False, ctx).value is True
        assert provider.resolve_boolean_details("rollout", False, ctx).value is True
        assert dispatch.call_count == 2
    provider.shutdown()


@pytest.mark.parametrize(("exporters", "expected"), [
    ("", True), ("console, otlp", True), ("otlp,console", True),
    ("console", False), ("none,otlp", False), ("my-otlp", False),
])
def test_dataway_metrics_exporter_list(monkeypatch, exporters, expected):
    from gfeature.telemetry import _dataway_metrics_configured

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://localhost/otel/v1/metrics")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "X-Token=test,To-Headless=true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", exporters)
    assert _dataway_metrics_configured() is expected
