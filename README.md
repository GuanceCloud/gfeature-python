# GFeature Python Provider

Python 3.10+ server-side OpenFeature Provider for GFeature.

Download the v0.7.0 source, then run the commands below from its root.

```sh
git clone --branch v0.7.0 --depth 1 https://github.com/GuanceCloud/gfeature-python.git
cd gfeature-python
```

- [Read your first flag](#read-your-first-flag)
- [Use an existing agent or Beacon](#beacon-and-opentelemetry)
- [Verify in Guance](#verify-the-result)

## Connect to DataWay

Replace each placeholder, including the angle brackets, with your own value. In the application shell, set the DataWay base URL, the workspace Client Token and the key of the environment where the flag is published.

```sh
export GFEATURE_ENDPOINT='<DATAWAY_URL>'
export GFEATURE_CLIENT_TOKEN='<CLIENT_TOKEN>'
export GFEATURE_ENVIRONMENT='<ENVIRONMENT_KEY>'
```

For your first read, copy the key of a published **Boolean** flag from Feature Flags and use the stable identifier of the user or subject you want to evaluate.

```sh
export FLAG_KEY='<FLAG_KEY>'
export TARGETING_KEY='<YOUR_TARGETING_KEY>'
```

The read program uses these last two values for the call. In your application, pass the current subject's ID at evaluation time. If a targeting rule uses other attributes, add the corresponding values from your application to the evaluation context.

For rules targeting an application version, pass the version as a string under the attribute key configured in Studio. [Application version targeting](docs/sdk-setup.md#target-users-by-application-version)

### Read your first flag

If your application already runs an OpenTelemetry agent, use the [agent setup](#beacon-and-opentelemetry). For a new application, create a virtual environment and install the DataWay extra from the SDK source directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[dataway]'
```

Save the following as `read_flag.py`. The DataWay helper uses your gateway and token to send metrics, traces and logs.

```python
import os

from gfeature import GFeatureProvider, load_config_from_env
from gfeature_otel import dataway_metrics
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

with dataway_metrics(load_config_from_env()) as config:
    try:
        api.set_provider_and_wait(GFeatureProvider(config))
        context = EvaluationContext(targeting_key=os.environ["TARGETING_KEY"])
        result = api.get_client().get_boolean_details(os.environ["FLAG_KEY"], False, context)
        if result.error_code:
            raise RuntimeError(result.error_message or result.error_code)
        print(result.value, result.variant, result.reason)
    finally:
        api.shutdown()
```

Run `python read_flag.py` from the same shell. The program displays the value, variant and reason returned for your subject. Set `GFEATURE_MODE=remote_ofrep` to evaluate on the server, or `GFEATURE_MODE=local_snapshot` to evaluate in the application. To use a local DataKit for metrics, see [DataKit direct writes](docs/sdk-setup.md#datakit-direct-writes).

## Beacon and OpenTelemetry

Use this path when an OpenTelemetry or Beacon agent starts your application. The agent initializes the exporters before your code registers gFeature. If your application configures a metric reader in code, [pass its meter provider to gFeature](#explicit-telemetry-providers).

### Install GFeature and OpenTelemetry

Create a virtual environment for the application. Install the provider and OTLP/HTTP exporters into it.

```sh
python3 -m venv /tmp/gfeature-python-venv
. /tmp/gfeature-python-venv/bin/activate
python -m pip install . opentelemetry-distro opentelemetry-exporter-otlp-proto-http
```

### Configure the service

For an agent sending to DataWay, apply the [DataWay exporter settings](docs/sdk-setup.md#send-telemetry-to-guance) before startup. Optionally set `OTEL_SERVICE_NAME` to identify the application.

### Read a flag with an agent

Save this as `/tmp/gfeature-python-quickstart.py`. The HTTP/Protobuf exporters
read the shared DataWay exporter settings.

```python
import os

from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    context = EvaluationContext(targeting_key=os.environ["TARGETING_KEY"])
    details = api.get_client().get_boolean_details(os.environ["FLAG_KEY"], False, context)
    if details.error_code:
        raise RuntimeError(details.error_message or details.error_code)
    print(f"{str(details.value).lower()} / {details.variant} / {details.reason}")
finally:
    api.shutdown()
```

Start the script with the OTel agent:

```sh
opentelemetry-instrument python /tmp/gfeature-python-quickstart.py
```

Let the process exit normally so the exporters can flush the final batch.

### Verify the result

1. Check that the read completed without an evaluation error. Compare the returned value, variant and reason with the published rules for your subject. A successful Boolean result can be `false`.
2. In Metrics, select `otel_service` and inspect `gfeature.evaluations` and `gfeature.evaluation.duration_count`. For delta data, sum points by outcome across the selected interval. Use per-series increases for cumulative data.
3. In Logs, find `gfeature.evaluate` for the same service and flag. Match its trace and span IDs to the evaluation span in APM. Select an always-on sampler for this verification.


### Start with Beacon

Beacon initializes the OpenTelemetry SDK from the `OTEL_*` variables before
your application starts. Use it with an entry point that leaves exporter setup
to Beacon. Create a dedicated virtual environment for this example.

```sh
python3 -m venv /tmp/gfeature-python-beacon-venv
. /tmp/gfeature-python-beacon-venv/bin/activate
python -m pip install . beacon-otel
```

Start the [same application](#read-a-flag-with-an-agent) with Beacon:

```sh
beacon python /tmp/gfeature-python-quickstart.py
```

For a service, prefix its usual startup command with `beacon`, then hit an
endpoint that evaluates a flag. If you also want FastAPI instrumentation,
install `beacon-otel[fastapi]` and start with `beacon uvicorn myapp:app`. See
[Beacon for Python](https://docs.guance.com/beacon/python/) for supported extras.

To check whether an evaluation produces a span before it reaches DataKit,
rerun the command with a console copy of the trace export:

```sh
OTEL_TRACES_EXPORTER=otlp,console beacon python /tmp/gfeature-python-quickstart.py
```

### OpenTelemetry fields

The instrumentation scope is `gfeature-python`. GFeature attaches
`gfeature.project`, `gfeature.environment`, `gfeature.mode`, and
`feature_flag.provider.name` to its metrics and spans. Your application
sets the resource attribute `service.name`, for example via `OTEL_SERVICE_NAME`.

| Signal | OTLP metrics and type | Span, span event or log | Additional metric attributes |
| --- | --- | --- | --- |
| Flag evaluation | `gfeature.evaluations` counter, `gfeature.evaluation.duration` histogram (ms) | `gfeature.evaluate` span and correlated log | All flag evaluation attributes listed below |
| Snapshot refresh | `gfeature.snapshot.refreshes` counter, `gfeature.snapshot.refresh.duration` histogram (ms) | `gfeature.snapshot.refresh` span | `gfeature.outcome` |
| Center health check | `gfeature.center.health_checks` counter, `gfeature.center.health_check.duration` histogram (ms) | `gfeature.center.health_check` span | `gfeature.outcome` |
| SSE connection | `gfeature.sse.connections` counter | `gfeature.sse.connect` span | `gfeature.outcome` |
| SSE event | `gfeature.sse.events` counter | `gfeature.sse.event` event | `gfeature.sse.event_type` |
| OpenFeature hook | `gfeature.hook.invocations` counter | `gfeature.hook.<stage>` event | `gfeature.hook.stage`, `gfeature.flag_key` |
| `track()` | `gfeature.tracking.events` counter | `gfeature.track` event | `gfeature.tracking.name`, `gfeature.outcome` |

For A/B reporting, repeated evaluations by the same user each increment
`gfeature.evaluations`. Each `track` call that reaches the provider increments
`gfeature.tracking.events` by one with its tracking name and outcome. To count
payments by group or sum revenue, pass the evaluated variant and payment
value to your business analytics through the tracking handler.

SDK 0.6.0 adds result metadata to evaluation logs and spans. Metrics can be grouped by flag version and snapshot revision. [Metadata fields and additional metric dimensions](docs/sdk-setup.md#evaluation-metadata)

**Flag evaluation attributes** are present on both evaluation metrics and
the `gfeature.evaluate` span when a resolution is recorded.

| OTLP attributes | Meaning |
| --- | --- |
| `feature_flag.key`, `gfeature.flag_key` | The requested `<FLAG_KEY>` |
| `feature_flag.result.variant` | The returned variant key, or an empty string when unavailable |
| `feature_flag.result.reason`, `gfeature.reason` | The reason reported for this evaluation |
| `gfeature.outcome` | `success` or `error` |
| `gfeature.error_code`, `error.type` | `FLAG_NOT_FOUND` on an applicable error, or an empty string on success |

The snapshot refresh, health check, and SSE connection spans carry the
common attributes. Their outcome is on the metrics. Failed operations set
the span error status and record an exception.
The three span events attach to the active span when available and carry the
same attributes as their corresponding counters.

The OTLP receiver stores `gfeature.evaluations` with its metric temporality.
Group by `feature_flag_key` and `feature_flag_result_variant` for evaluation counts.
Dotted attribute names become underscore-separated tags. Instrument names retain
their dots, as in `gfeature.evaluation.duration_count`.

## Local and remote evaluation

Use the [connection settings](#connect-to-dataway) and the same Flag Key and targeting key for both modes.

For the agent example, install the package, `opentelemetry-distro` and `opentelemetry-exporter-otlp-proto-http` in the active virtual environment. Run from the SDK checkout after exporting the flag connection and Metrics settings.

```sh
GFEATURE_MODE=local_snapshot opentelemetry-instrument python examples/read_flag.py
GFEATURE_MODE=remote_ofrep opentelemetry-instrument python examples/read_flag.py
```

A successful read prints the value, variant and reason for this subject. Both `true` and `false` are valid Boolean results.

## Configuration

For a published environment, use the
[Guance DataWay settings](docs/sdk-setup.md#connect-through-guance-dataway).
To build a wheel and source distribution from a checkout, run
`python -m pip install build` and `python -m build` in the directory containing
the SDK's `pyproject.toml`. Both packages are written to `dist/`.

`Mode.LOCAL_SNAPSHOT` evaluates verified snapshots in-process with SSE, polling,
ETag, cache/stale fallback, and manual refresh. `Mode.REMOTE_OFREP` evaluates at
the center and performs a startup health check by default.

Snapshot or SSE authorization failures (HTTP 401/403) discard the active
snapshot and retire its disk-cache generation. A confirmed `404 VIEW_EMPTY`
also records the published empty revision, so a snapshot at or below that
revision cannot be restored. Temporary snapshot failures such as HTTP 429/503
can still use a previously verified snapshot within the stale limit. Endpoint
caches are scoped by the endpoint and configured credential. With a dynamic
token source, keep the source on one binding and use separate cache directories
for different bindings. Fetch a snapshot online before relying on offline startup.

Every top-level context, object value, and programmatic snapshot JSON graph is
limited to 100,000 logical value nodes and 128 levels. Validation happens before
copying or serialization, so cyclic or heavily shared caller-owned graphs fail
closed.

The local Provider verifies RFC 8785 JCS/SHA-256 on network and cache reads.
The SDK accepts checksum-only delivery. Signed snapshots, nonempty trust bundles and attempts to enable Ed25519 verification are rejected.

For rollback protection outside the replaceable cache, set
`snapshot_revision_guard` to an application object implementing
`check_and_advance(SnapshotCheckpoint)`. The operation must atomically persist a
per-scope high-water mark; any error prevents snapshot installation. It is
available only in local-snapshot mode.

### Explicit telemetry providers

Pass application-owned providers when GFeature needs a different telemetry
pipeline from the global one. The application manages exporters and shutdown.
See [OpenTelemetry Python exporters](https://opentelemetry.io/docs/languages/python/exporters/)
to configure the tracer, meter and logger providers.

```python
from gfeature import Config, TelemetryConfig

config = Config(
    project="<PROJECT_NAME>",
    environment="<ENVIRONMENT_KEY>",
    initial_snapshot=snapshot,
    telemetry=TelemetryConfig(
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        logger_provider=logger_provider,
    ),
)
```

An application's OpenTelemetry exporters can also send these signals to Datadog
or other backends.

### Custom HTTP transport

For custom roots, mTLS, or proxy behavior, construct a standard-library
`OpenerDirector` and pass it as `Config(http_opener=...)`. The same opener is
used for snapshot, OFREP, health, and SSE requests. GFeature rebuilds its
handler chain with redirects disabled so client tokens cannot cross origins.
