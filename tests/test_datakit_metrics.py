import json
from pathlib import Path
from unittest.mock import patch

from gfeature.datakit_metrics import DataKitMeter


def test_delta_windows_and_failed_write(monkeypatch):
    fixture = json.loads((Path(__file__).parents[1] / "testdata/datakit-metrics/delta.json").read_text())
    monkeypatch.setenv("GFEATURE_METRICS_EXPORTER", "datakit")
    monkeypatch.setenv("GFEATURE_DATAKIT_METRICS_ENDPOINT", "http://localhost/v1/write/metric")
    meter = DataKitMeter.configured()
    assert meter is not None
    counts = meter.create_counter("gfeature.evaluations")
    duration = meter.create_histogram("gfeature.evaluation.duration", "ms")
    tags = {"feature_flag.result.variant": "blue"}
    with patch("http.client.HTTPConnection") as http:
        connection = http.return_value
        connection.getresponse.return_value.status = 503
        for i, count in enumerate(fixture["windows"]):
            for _ in range(count):
                counts.add(1, tags)
            if i == 0:
                for value in fixture["durations"]:
                    duration.record(value, tags)
            meter.flush()
        meter.flush()
    batches = [json.loads(call.args[2]) for call in connection.request.call_args_list]
    assert [batch[0]["fields"]["gfeature.evaluations"] for batch in batches] == fixture["windows"]
    assert all(p["measurement"] == "otel_service" and p["tags"]["feature_flag_result_variant"] == "blue"
               and p["tags"]["__temporality"] == "delta" for batch in batches for p in batch)
    summary = batches[0][1]["fields"]
    assert {s: summary["gfeature.evaluation.duration_" + s] for s in fixture["summary"]} == fixture["summary"]
    assert {p["tags"]["le"]: p["fields"]["gfeature.evaluation.duration_bucket"]
            for p in batches[0][2:]} == fixture["buckets"]


def test_limit_and_fork_discard_parent_batch(monkeypatch):
    monkeypatch.setenv("GFEATURE_METRICS_EXPORTER", "datakit")
    monkeypatch.setenv("GFEATURE_DATAKIT_METRICS_ENDPOINT", "http://localhost/v1/write/metric")
    meter = DataKitMeter.configured()
    counter = meter.create_counter("gfeature.evaluations")
    with patch("threading.Timer"), patch("http.client.HTTPConnection") as http:
        http.return_value.getresponse.return_value.status = 200
        for idx in range(140):
            counter.add(1, {"feature_flag.key": str(idx)})
        assert len(meter.series) == 128
        counter.add(1, {"feature_flag.key": "0"})
        assert sum(s.total for s in meter.series.values()) == 129
        with patch("os.getpid", return_value=meter.pid + 1):
            counter.add(1, {"feature_flag.key": "child"})
            meter.flush()
        payload = json.loads(http.return_value.request.call_args.args[2])
        assert len(payload) == 1 and payload[0]["tags"]["feature_flag_key"] == "child"
