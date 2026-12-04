import json
import os
from pathlib import Path

import pytest
from openfeature.evaluation_context import EvaluationContext

from metrics_fixture import make_provider
from gfeature import Config, GFeatureProvider, Mode, Snapshot

VECTORS = Path(__file__).resolve().parents[1] / "testdata" / "evaluator-rollout"


@pytest.mark.parametrize(
    "case", json.loads((VECTORS / "invalid-rules.json").read_text(encoding="utf-8"))["cases"],
    ids=lambda case: case["name"],
)
def test_invalid_rollout_fields(case: dict) -> None:
    source = json.loads((VECTORS / "snapshot.json").read_text(encoding="utf-8"))
    source["flags"]["omitted-exposure"]["rules"][0].update(case["fields"])
    with pytest.raises(ValueError):
        Snapshot(source)


def test_local_and_remote_rollout_vectors() -> None:
    source = json.loads((VECTORS / "snapshot.json").read_text(encoding="utf-8"))
    vectors = json.loads((VECTORS / "vectors.json").read_text(encoding="utf-8"))["cases"]
    local = make_provider(Config(
        project=source["project"], environment=source["environment"], initial_snapshot=source,
    ))
    endpoint = os.getenv("GFEATURE_TEST_OFREP_ENDPOINT")
    remote = make_provider(Config(
        project=source["project"], environment=source["environment"], endpoint=endpoint, mode=Mode.REMOTE_OFREP,
    )) if endpoint else None

    local.initialize(EvaluationContext())
    try:
        if remote:
            remote.initialize(EvaluationContext())
        for vector in vectors:
            attributes = dict(vector["context"])
            targeting_key = attributes.pop("targetingKey", None)
            context = EvaluationContext(targeting_key=targeting_key, attributes=attributes)
            result = local.resolve_string_details(vector["flagKey"], "fallback", context)
            expected = vector["expected"]
            assert result.error_code is None, vector["name"]
            assert (result.value, result.variant, result.reason) == (
                expected["value"], expected["variant"], expected["reason"],
            ), vector["name"]
            assert result.flag_metadata.get("gfeature.rule_id") == expected.get("ruleId"), vector["name"]
            assert result.flag_metadata.get("gfeature.override") == expected.get("override"), vector["name"]
            assert result.flag_metadata.get("gfeature.prerequisite_flag") == expected.get("prerequisiteFlag"), vector["name"]
            assert result.flag_metadata["gfeature.snapshot_revision"] == source["revision"], vector["name"]
            if remote and targeting_key:
                wire = remote.resolve_string_details(vector["flagKey"], "fallback", context)
                assert wire.error_code is None, vector["name"]
                assert (wire.value, wire.variant, wire.reason) == (
                    result.value, result.variant, expected.get("ofrepReason", result.reason),
                ), vector["name"]
                for field in ("rule_id", "override", "prerequisite_flag", "snapshot_revision"):
                    assert wire.flag_metadata.get(f"gfeature.{field}") == result.flag_metadata.get(f"gfeature.{field}"), vector["name"]
    finally:
        local.shutdown()
        if remote:
            remote.shutdown()

    with pytest.raises(ValueError, match="unsupported evaluator version"):
        Snapshot({**source, "evaluatorVersion": 2})
    with pytest.raises(ValueError, match="unsupported snapshot schema version"):
        Snapshot({**source, "schemaVersion": 2})
