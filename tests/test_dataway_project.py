import json
from dataclasses import replace
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.response import addinfourl

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ErrorCode, ProviderNotReadyError

from metrics_fixture import make_provider
from gfeature import Config, GFeatureProvider, Mode
from gfeature.transport import Response


SNAPSHOT = (Path(__file__).parents[1] / "testdata/snapshot-integrity/backend-checksum.json").read_bytes()


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("project", ["", "ws1", "checkout"])
def test_dataway_optional_project_on_all_runtime_requests(monkeypatch, project, mode):
    config = Config(environment="prod", client_token="token", endpoint="https://dataway.example",
                    disable_sse=True, mode=mode)
    if project:
        config = replace(config, project=project)
    provider = make_provider(config)
    paths = []
    transport = provider._runtime.transport

    def reply(request, **kwargs):
        url = urlsplit(request.full_url)
        paths.append(url.path)
        expected = {"environment": ["prod"], "to_headless": ["true"]}
        if project:
            expected["project"] = [project]
        assert parse_qs(url.query, keep_blank_values=True) == expected
        assert request.get_header("X-token") == "token"
        payload = SNAPSHOT if url.path.endswith("/snapshot") else json.dumps(
            {"key": "layout", "value": "紧凑", "variant": "compact"}
        ).encode()
        return addinfourl(BytesIO(payload), Message(), request.full_url, 200)

    monkeypatch.setattr(transport._opener, "open", reply)
    try:
        provider.initialize(EvaluationContext())
        assert provider.resolve_string_details("layout", "missing").value == "紧凑"
        if mode == Mode.LOCAL_SNAPSHOT:
            transport.open_stream(config.runtime_url("/events")).close()
            expected_paths = ["/snapshot", "/events"]
        else:
            expected_paths = ["/healthz", "/ofrep/v1/evaluate/flags/layout"]
        assert paths == ["/v1/gfeature" + path for path in expected_paths]
    finally:
        provider.shutdown()


@pytest.mark.parametrize("project", ["", "checkout"])
def test_dataway_project_cache_and_scope(monkeypatch, tmp_path, project):
    config = Config(project=project, endpoint="https://dataway.example", client_token="token", environment="prod",
                    cache_dir=tmp_path, disable_sse=True, refresh_interval=3600, max_stale=10**9)
    reply = Response(200, {}, SNAPSHOT)

    def provider(settings):
        instance = make_provider(settings)
        monkeypatch.setattr(instance._runtime.transport, "request_json", lambda *args, **kwargs: reply)
        return instance

    for settings in (replace(config, client_token="", project="checkout"), replace(config, environment="other")):
        rejected = provider(settings)
        with pytest.raises(ProviderNotReadyError, match="scope"):
            rejected.initialize(EvaluationContext())
        rejected.shutdown()

    live = provider(config)
    live.initialize(EvaluationContext())
    live.shutdown()
    reply = Response(503, {}, b"")
    for settings in (replace(config, client_token="other"), replace(config, environment="other")):
        isolated = provider(settings)
        with pytest.raises(ProviderNotReadyError, match="503"):
            isolated.initialize(EvaluationContext())
        isolated.shutdown()

    restored = provider(config)
    try:
        restored.initialize(EvaluationContext())
        assert restored.resolve_string_details("layout", "missing").value == "紧凑"
        reply = Response(403, {}, b"")
        with pytest.raises(RuntimeError, match="403"):
            restored.refresh()
        assert restored.resolve_string_details("layout", "missing").error_code is ErrorCode.PROVIDER_NOT_READY
    finally:
        restored.shutdown()

    reply = Response(503, {}, b"")
    cold = provider(config)
    with pytest.raises(ProviderNotReadyError, match="503"):
        cold.initialize(EvaluationContext())
    cold.shutdown()


def test_direct_center_and_environment_still_required():
    with pytest.raises(ValueError, match="project"):
        Config(endpoint="https://center.example", environment="prod")
    with pytest.raises(ValueError, match="environment"):
        Config(endpoint="https://dataway.example", client_token="token")
