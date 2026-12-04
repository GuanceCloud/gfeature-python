from dataclasses import replace

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from gfeature import Config, GFeatureProvider


def make_provider(config: Config) -> GFeatureProvider:
    reader = InMemoryMetricReader()
    meters = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)

    def exported_pipelines():
        batch = reader.get_metrics_data()
        return [point.attributes["gfeature.pipeline.id"]
                for resource in batch.resource_metrics for scope in resource.scope_metrics
                for metric in scope.metrics if metric.name == "gfeature.evaluations"
                for point in metric.data.data_points if "gfeature.pipeline.id" in point.attributes]

    return GFeatureProvider(replace(config, telemetry=replace(
        config.telemetry, meter_provider=meters, exported_pipelines=exported_pipelines)))
