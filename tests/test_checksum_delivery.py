import json
from dataclasses import replace
from pathlib import Path

import pytest
from openfeature.evaluation_context import EvaluationContext
from openfeature.exception import ProviderNotReadyError

from metrics_fixture import make_provider
from gfeature import Config, GFeatureProvider, SnapshotSource, TelemetryConfig
from gfeature.transport import Response


def test_backend_checksum_is_required_for_delivery_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = (
        Path(__file__).parents[1] / "testdata/snapshot-integrity/backend-checksum.json"
    ).read_bytes()
    weak_tag = 'W/"snapshot-5-server_snapshot"'
    response = Response(200, {"ETag": weak_tag}, payload)
    config = Config(
        "ws1", "prod", endpoint="https://flags.example.test", cache_dir=tmp_path / "live",
        disable_sse=True, refresh_interval=3600, retry_initial=3600, retry_max=3600,
        max_stale=3650 * 24 * 3600,
    )

    def provider(settings: Config) -> GFeatureProvider:
        result = make_provider(settings)
        monkeypatch.setattr(result._runtime.transport, "request_json", lambda *_, **__: response)
        return result

    live = provider(config)
    try:
        live.initialize(EvaluationContext())
        assert live.resolve_string_details("layout", "fallback").value == "紧凑"

        response = Response(304, {"ETag": weak_tag}, b"")
        live.refresh()
        response = Response(304, {"ETag": 'W/"snapshot-5-client_eval"'}, b"")
        with pytest.raises(RuntimeError, match="matching conditional request"):
            live.refresh()

        bare = json.loads(payload)
        integrity = bare.pop("integrity")
        invalid = [
            bare,
            {**bare, "integrity": None},
            {**bare, "integrity": {**integrity, "algorithm": "sha512"}},
            {**bare, "integrity": {**integrity, "canonicalization": "jcs"}},
            {**bare, "integrity": {**integrity, "checksum": "A" * 64}},
            {**bare, "integrity": {**integrity, "signature": ""}},
            {**bare, "revision": 6, "integrity": integrity},
        ]
        for index, candidate in enumerate(invalid):
            rejected = json.dumps(candidate).encode()
            response = Response(200, {}, rejected)
            with pytest.raises(ValueError):
                live.refresh()
            assert live.diagnostics().revision == 5

            invalid_cache = tmp_path / f"invalid-{index}"
            invalid_cache.mkdir()
            network = provider(replace(config, cache_dir=invalid_cache))
            try:
                with pytest.raises(ProviderNotReadyError):
                    network.initialize(EvaluationContext())
            finally:
                network.shutdown()

            (invalid_cache / "ws1-prod.json").write_bytes(rejected)
            cached = provider(replace(config, endpoint="", cache_dir=invalid_cache))
            try:
                with pytest.raises(ProviderNotReadyError):
                    cached.initialize(EvaluationContext())
            finally:
                cached.shutdown()
    finally:
        live.shutdown()

    response = Response(503, {}, b"")
    cached = provider(config)
    try:
        cached.initialize(EvaluationContext())
        assert cached.diagnostics().snapshot_source == SnapshotSource.CACHE
        assert cached.diagnostics().revision == 5
        assert cached.resolve_string_details("layout", "fallback").value == "紧凑"
    finally:
        cached.shutdown()

    response = Response(200, {}, payload)
    with pytest.raises(ValueError, match="signing is disabled"):
        replace(config, require_signed_snapshots=True)
