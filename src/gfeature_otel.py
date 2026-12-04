"""Application-owned DataWay telemetry for the Python example."""

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace

from gfeature.config import Config


@contextmanager
def dataway_metrics(config: Config, *, service_name: str | None = None,
                   service_instance_id: str | None = None) -> Iterator[Config]:
    """Use the workspace gateway for logs and traces and the selected metrics writer."""
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    if not config.client_token:
        raise ValueError("DataWay telemetry requires a Client Token")
    attributes = {}
    if service_name:
        attributes["service.name"] = service_name
    if service_instance_id:
        attributes["service.instance.id"] = service_instance_id
    resource = Resource.create(attributes)
    base = config.endpoint.rstrip("/") + "/otel/v1/"
    headers = {"X-Token": config.client_token, "To-Headless": "true"}
    with ExitStack() as stack:
        traces = TracerProvider(resource=resource, shutdown_on_exit=False)
        stack.callback(traces.shutdown)
        traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=base + "traces", headers=headers)))
        logs = LoggerProvider(resource=resource, shutdown_on_exit=False)
        stack.callback(logs.shutdown)
        logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=base + "logs", headers=headers)))
        telemetry = replace(config.telemetry, tracer_provider=traces, logger_provider=logs)
        if os.getenv("GFEATURE_METRICS_EXPORTER") != "datakit":
            exporter = OTLPMetricExporter(endpoint=base + "metrics", headers=headers, preferred_temporality={
                Counter: AggregationTemporality.DELTA, Histogram: AggregationTemporality.DELTA,
            })
            reader = PeriodicExportingMetricReader(exporter, export_interval_millis=1000)
            meters = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False)
            stack.callback(meters.shutdown)
            telemetry = replace(telemetry, meter_provider=meters)
        yield replace(config, telemetry=telemetry)
