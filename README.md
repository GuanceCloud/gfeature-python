# GFeature Python Provider

Python 3.10+ server-side OpenFeature Provider for GFeature. Run the installation commands from the Python SDK directory containing `pyproject.toml`. [Python SDK source](https://github.com/GuanceCloud/gfeature-python)

- [Connect Python to Guance with Beacon or OpenTelemetry](#beacon-and-opentelemetry)
- [Verify in Guance](#verify-the-result)

## Send metrics to the gfeature measurement

For local snapshot or remote OFREP evaluation, select the DataKit exporter and
set the URL of your DataKit HTTP metric writer before starting the application.

```sh
export GFEATURE_METRICS_EXPORTER=datakit
export GFEATURE_DATAKIT_METRICS_ENDPOINT='<YOUR_DATAKIT_BASE_URL>/v1/write/metric'
# export OTEL_SERVICE_NAME=checkout-api  # Optional service label for filtering metrics.
```

`OTEL_SERVICE_NAME` is optional. When it is unset or empty, metrics still go to
`gfeature` and the writer omits the `service` tag. Set it to your application's
service name to filter by service.

Set the [flag connection variables](#local-and-remote-evaluation) for your flag service or the local mock. The example reads the Boolean flag `demo.enabled` and flushes metrics on shutdown.

From the Python SDK directory containing `pyproject.toml`, install the provider in your virtual environment for the [Python example](examples/read_flag.py).

```sh
python -m pip install .
```

```sh
GFEATURE_MODE=local_snapshot python examples/read_flag.py
GFEATURE_MODE=remote_ofrep python examples/read_flag.py
```

Group the evaluation count by `gfeature_mode` to see `local_snapshot` and `remote_ofrep` separately.

In Guance Metrics, select **gfeature** and sum **gfeature.evaluations** over the
time window. Filter on `gfeature_outcome=success`, then group by
`feature_flag_result_variant`. Each point contains the increment for that
interval. Duration fields use milliseconds and include cumulative buckets.

The SDK flushes about ten seconds after the first sample in a window and at
provider shutdown. Close the provider before exiting a short-lived process.

Tracing uses the application's OpenTelemetry tracer. To return metric export to the
application's meter, set `GFEATURE_METRICS_EXPORTER=otel`.

## Local and remote evaluation

[Start the local mock](docs/sdk-setup.md#start-the-local-mock) and export its
`GFEATURE_*` connection settings. For a published flag, set the following in your application
shell and substitute its Boolean flag key in the example.

```sh
export GFEATURE_ENDPOINT='<YOUR_DATAWAY_BASE_URL>'
export GFEATURE_CLIENT_TOKEN='<YOUR_WORKSPACE_CLIENT_TOKEN>'
export GFEATURE_ENVIRONMENT='<YOUR_ENVIRONMENT_KEY>'
# export GFEATURE_PROJECT=checkout  # Optional business name.
```

Choose a name such as `checkout` or
`growth-experiment` if you want to label SDK telemetry. The SDK sends
`project` only when configured. Kodo uses the Client Token to select the
workspace, so both settings read the same flags for the same environment and context.

For a direct-center connection, use the project in that center’s snapshot.
The bundled mock uses `demo`.

For the DataWay example, activate your application virtual environment and run
`python -m pip install .` from the Python SDK directory containing `pyproject.toml`.
Save this as `read_flag.py`.

```python
from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    context = EvaluationContext(targeting_key="user-42", attributes={"plan": "pro"})
    result = api.get_client().get_boolean_details("demo.enabled", False, context)
    print(f"{str(result.value).lower()} / {result.variant} / {result.reason}")
finally:
    api.shutdown()
```

**Local snapshot.** The provider downloads the snapshot and evaluates the rule in your process.

```sh
GFEATURE_MODE=local_snapshot python read_flag.py
```

**Remote OFREP.** The provider sends the flag key and evaluation context to the endpoint for each read.

```sh
GFEATURE_MODE=remote_ofrep python read_flag.py
```

With the bundled mock, both runs print `true / on / TARGETING_MATCH`.

## Beacon and OpenTelemetry

**For the default OTel metrics path and for tracing, configure OpenTelemetry.** Start
OpenTelemetry before registering the GFeature Provider. The first example calls
`initialize()` to configure both OTLP exporters from the environment.
If your application already initializes OpenTelemetry, reuse its providers
and verify that both exporters send to DataKit. Beacon can also initialize
those providers at startup.

For the Guance checks below, GFeature sends metric deltas directly to DataKit.
The application's OpenTelemetry tracer exports `gfeature.evaluate` spans.

### Install GFeature and OpenTelemetry

Create a virtual environment for the application. Install the provider and OTLP/HTTP exporters into it.

```sh
python3 -m venv /tmp/gfeature-python-venv
. /tmp/gfeature-python-venv/bin/activate
python -m pip install . opentelemetry-distro opentelemetry-exporter-otlp-proto-http
```

### Prepare the DataKit receiver

In your target Guance workspace, open **Integrations → DataKit** and run the
generated installation command on the DataKit host. On a standard Linux
installation, copy the OpenTelemetry sample if the receiver is new:

```sh
sudo cp /usr/local/datakit/conf.d/samples/opentelemetry.conf.sample \
  /usr/local/datakit/conf.d/opentelemetry.conf
```

Use the existing `opentelemetry.conf` if the input is already configured.
Check the HTTP routes under `[inputs.opentelemetry.http]`:

```toml
[inputs.opentelemetry.http]
  trace_api = "/otel/v1/traces"
  metric_api = "/otel/v1/metrics"
```

Run `sudo datakit service restart` on the DataKit host. From the Python host or
container, run `curl -fsS http://127.0.0.1:9529/v1/ping`. If DataKit runs
elsewhere, use its reachable address in the ping command and the OTLP
endpoint below. See the [DataKit OpenTelemetry input](https://docs.guance.com/integrations/opentelemetry/)
for container setup.

### Configure the Python application

[Start the local mock](docs/sdk-setup.md#start-the-local-mock) and export its
`GFEATURE_*` variables in the application terminal. Set the
OpenTelemetry variables in the same terminal. `GFEATURE_ENDPOINT` points
to the flag configuration service. `OTEL_EXPORTER_OTLP_ENDPOINT` points
to DataKit.

```sh
export OTEL_SERVICE_NAME=gfeature-python-demo  # Optional. The APM example below filters by this name.
export GFEATURE_METRICS_EXPORTER=datakit
export GFEATURE_DATAKIT_METRICS_ENDPOINT=http://127.0.0.1:9529/v1/write/metric
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:9529/otel
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_TRACES_EXPORTER=otlp
export OTEL_METRICS_EXPORTER=otlp
export OTEL_LOGS_EXPORTER=none
export OTEL_METRIC_EXPORT_INTERVAL=5000
```

### Read your first flag

Save this as `/tmp/gfeature-python-quickstart.py`. The HTTP/Protobuf exporters
read the DataKit base URL above and append `/v1/traces` and `/v1/metrics`.

```python
from opentelemetry.instrumentation.auto_instrumentation import initialize

initialize()

from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    context = EvaluationContext(targeting_key="user-42", attributes={"plan": "pro"})
    details = api.get_client().get_boolean_details("demo.enabled", False, context)
    print(f"{str(details.value).lower()} / {details.variant} / {details.reason}")
finally:
    api.shutdown()
```

Run the script:

```sh
python /tmp/gfeature-python-quickstart.py
```

Let the process exit normally so GFeature flushes its metrics and OpenTelemetry flushes its spans. For a
service, call `initialize()` before importing the application and any libraries
it instruments. See
[OpenTelemetry programmatic initialization](https://opentelemetry.io/docs/zero-code/python/troubleshooting/#use-programmatic-auto-instrumentation).

### Verify the result

1. Confirm the program prints `true / on / TARGETING_MATCH`. For your own
   service, start it with telemetry configured and send a request that
   reads a flag.
2. In Guance **APM → Traces**, filter by service `gfeature-python-demo` and
   open `gfeature.evaluate` for the flag `demo.enabled`.
3. In Guance **Metrics**, select the `gfeature` measurement and filter by
   `gfeature_outcome=success`. Sum `gfeature.evaluations`
   over the run and group by `feature_flag_result_variant`. One successful read
   of the demo flag adds one to `on`. For latency, inspect
   the number of timed reads in `gfeature.evaluation.duration_count` and their
   total milliseconds in `gfeature.evaluation.duration_sum`.

If traces arrive but counts are missing, confirm the running service has
`GFEATURE_METRICS_EXPORTER=datakit` and that its DataKit HTTP writer accepts
`POST /v1/write/metric`. Close the GFeature provider before the process exits.

### Start with Beacon

Beacon initializes the OpenTelemetry SDK from the `OTEL_*` variables before
your application starts. Use it with an entry point that leaves exporter setup
to Beacon. Create a dedicated virtual environment for this example.

```sh
python3 -m venv /tmp/gfeature-python-beacon-venv
. /tmp/gfeature-python-beacon-venv/bin/activate
python -m pip install . beacon-otel
```

Save this as `/tmp/gfeature-python-agent.py`:

```python
from gfeature import GFeatureProvider, load_config_from_env
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

try:
    api.set_provider_and_wait(GFeatureProvider(load_config_from_env()))
    context = EvaluationContext(targeting_key="user-42", attributes={"plan": "pro"})
    details = api.get_client().get_boolean_details("demo.enabled", False, context)
    print(f"{str(details.value).lower()} / {details.variant} / {details.reason}")
finally:
    api.shutdown()
```

With the same `OTEL_*` settings above, start the application with Beacon:

```sh
beacon python /tmp/gfeature-python-agent.py
```

For a service, prefix its usual startup command with `beacon`, then hit an
endpoint that evaluates a flag. If you also want FastAPI instrumentation,
install `beacon-otel[fastapi]` and start with `beacon uvicorn myapp:app`. See
[Beacon for Python](https://docs.guance.com/beacon/python/) for supported extras.

To check whether an evaluation produces a span before it reaches DataKit,
rerun the command with a console copy of the trace export:

```sh
OTEL_TRACES_EXPORTER=otlp,console beacon python /tmp/gfeature-python-agent.py
```

### OpenTelemetry fields

The instrumentation scope is `gfeature-python`. GFeature attaches
`gfeature.project`, `gfeature.environment`, `gfeature.mode`, and
`feature_flag.provider.name` to its metrics and spans. Your application
sets the resource attribute `service.name`, for example via `OTEL_SERVICE_NAME`.

| Signal | OTLP metrics and type | OTLP span or span event | Additional metric attributes |
| --- | --- | --- | --- |
| Flag evaluation | `gfeature.evaluations` counter, `gfeature.evaluation.duration` histogram (ms) | `gfeature.evaluate` span | All flag evaluation attributes listed below |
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

**Flag evaluation attributes** are present on both evaluation metrics and
the `gfeature.evaluate` span when a resolution is recorded.

| OTLP attributes | Example value |
| --- | --- |
| `feature_flag.key`, `gfeature.flag_key` | `demo.enabled` |
| `feature_flag.result.variant` | `on`, or an empty string if no variant was returned |
| `feature_flag.result.reason`, `gfeature.reason` | `TARGETING_MATCH` |
| `gfeature.outcome` | `success` or `error` |
| `gfeature.error_code`, `error.type` | `FLAG_NOT_FOUND` on an applicable error, or an empty string on success |

The snapshot refresh, health check, and SSE connection spans carry the
common attributes. Their outcome is on the metrics. Failed operations set
the span error status and record an exception.
The three span events attach to the active span when available and carry the
same attributes as their corresponding counters.

The direct writer stores `gfeature.evaluations` in the `gfeature` measurement.
Group by `feature_flag_key` and `feature_flag_result_variant` for evaluation counts.
Dotted attribute names become underscore-separated tags. Instrument names retain
their dots, as in `gfeature.evaluation.duration_count`.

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
to configure the tracer and meter providers.

```python
from gfeature import TelemetryConfig

config = Config(
    project="demo",
    environment="development",
    initial_snapshot=snapshot,
    telemetry=TelemetryConfig(
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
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
