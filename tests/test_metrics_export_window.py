import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from openfeature.evaluation_context import EvaluationContext
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from gfeature import Config, GFeatureProvider
from gfeature_otel import dataway_metrics


@pytest.mark.parametrize("transport", ["otel", "datakit"])
def test_correlated_evaluation_exports(transport, monkeypatch):
    batches = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            batches.append((self.path, self.headers, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        worker = threading.Thread(target=receiver.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{receiver.server_port}"
            monkeypatch.setenv("GFEATURE_METRICS_EXPORTER", transport)
            monkeypatch.setenv("GFEATURE_DATAKIT_METRICS_ENDPOINT", url + "/v1/write/metric")
            monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=qa")
            snap = json.loads((Path(__file__).parents[1] / "testdata/evaluator-v1/vectors.json").read_text())["snapshot"]
            cfg = Config(endpoint=url, client_token="example", environment=snap["environment"], initial_snapshot=snap)
            with dataway_metrics(cfg) as config:
                provider = GFeatureProvider(replace(config, endpoint="", client_token="", project=snap["project"]))
                ctx = EvaluationContext(targeting_key="user-3")
                provider.initialize(ctx)
                try:
                    for flag in ["rollout"] * 5 + ["missing"]:
                        result = provider.resolve_boolean_details(flag, False, ctx)
                        assert bool(result.error_code) == (flag == "missing")
                finally:
                    provider.shutdown()
        finally:
            receiver.shutdown()
            worker.join()

    logs, spans, counts = [], [], []
    for path, headers, body in batches:
        if path == "/v1/write/metric":
            assert transport == "datakit" and headers.get("X-Token") is None
            for point in json.loads(body):
                assert point["measurement"] == "otel_service"
                if "gfeature.evaluations" in point["fields"]:
                    counts.append(point["fields"]["gfeature.evaluations"])
            continue
        assert headers["X-Token"] == "example" and headers["To-Headless"] == "true"
        if path == "/otel/v1/metrics":
            assert transport == "otel"
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                attrs = {a.key: a.value.string_value for a in resource.resource.attributes}
                assert "metrics_measurement" not in attrs and attrs["deployment.environment.name"] == "qa"
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "gfeature.evaluations":
                            counts.extend(p.as_int for p in metric.sum.data_points)
        elif path == "/otel/v1/traces":
            spans.extend(s for r in ExportTraceServiceRequest.FromString(body).resource_spans
                         for group in r.scope_spans for s in group.spans if s.name == "gfeature.evaluate")
        else:
            assert path == "/otel/v1/logs"
            logs.extend(l for r in ExportLogsServiceRequest.FromString(body).resource_logs
                        for group in r.scope_logs for l in group.log_records if l.body.string_value == "gfeature.evaluate")
    assert sum(counts) == len(logs) == len(spans) == 6
    assert sorted((s.trace_id, s.span_id) for s in spans) == sorted((l.trace_id, l.span_id) for l in logs)
    outcomes = [a.value.string_value for l in logs for a in l.attributes if a.key == "gfeature.outcome"]
    assert sorted(outcomes) == ["error"] + ["success"] * 5
