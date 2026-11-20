from __future__ import annotations

import base64
import copy
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from gfeature import Snapshot, seal_snapshot
from gfeature.revision import changed_flag_keys, same_revision

ROOT = Path(__file__).parents[1]


def test_evaluator_v1_shared_vectors() -> None:
    vectors = json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )
    assert vectors["formatVersion"] == 1
    snapshot = Snapshot(vectors["snapshot"])
    for case in vectors["cases"]:
        result = snapshot.evaluate_at(
            case["flagKey"],
            case["defaultValue"],
            case["context"],
            datetime.fromisoformat(case["now"].replace("Z", "+00:00")),
        )
        expected = case["expected"]
        assert result.value == expected["value"], case["name"]
        assert result.variant == expected.get("variant"), case["name"]
        assert result.reason == expected["reason"], case["name"]
        assert result.error_code == expected.get("errorCode", ""), case["name"]
        assert result.metadata.get("gfeature.rule_id") == expected.get("ruleId"), case[
            "name"
        ]


def test_integrity_v1_shared_vector() -> None:
    vector = json.loads(
        (ROOT / "testdata/integrity-v1/vector.json").read_text()
    )
    seed = base64.b64decode(vector["seedBase64"])
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    sealed = seal_snapshot(vector["snapshot"], vector["keyId"], private_key)
    integrity = sealed["integrity"]
    assert integrity["checksum"] == vector["expectedChecksum"]
    assert integrity["signature"] == vector["expectedSignature"]
    snapshot = Snapshot(sealed)
    snapshot.verify({vector["keyId"]: private_key.public_key()}, True)


def test_signed_snapshot_cache_serialization_preserves_original_document() -> None:
    vector = json.loads(
        (ROOT / "testdata/integrity-v1/cache-roundtrip.json").read_text()
    )
    public_key = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(vector["seedBase64"])
    ).public_key()
    trusted = {vector["keyId"]: public_key}
    snapshot = Snapshot(vector["snapshot"])
    snapshot.verify(trusted, True)
    payload = snapshot.to_json()
    serialized = json.loads(payload)
    assert serialized["segments"] == {}
    assert serialized["flags"]["enabled"]["rules"] == []
    Snapshot.from_json(payload).verify(trusted, True)


def test_revision_v1_shared_vector() -> None:
    vector = json.loads((ROOT / "testdata/revision-v1/vector.json").read_text())
    current = Snapshot(vector["current"])
    next_snapshot = Snapshot(vector["next"])
    assert changed_flag_keys(current, next_snapshot) == vector["expectedChanged"]


@pytest.mark.parametrize("in_segment", [False, True])
def test_revision_distinguishes_boolean_and_numeric_rule_values(in_segment: bool) -> None:
    data = _vector_snapshot()
    rule = data["flags"]["segment-window"]["rules"][0]
    condition = {"attribute": "eligible", "operator": "equals", "value": True}
    if in_segment:
        data["segments"]["beta"]["conditions"] = [condition]
    else:
        rule["conditions"] = [condition]
    current = Snapshot(data)
    condition["value"] = 1
    numeric = Snapshot(data)
    assert not same_revision(current, numeric)
    data["revision"] += 1
    assert changed_flag_keys(current, Snapshot(data)) == ["prerequisite", "segment-window"]
    condition["value"] = 1.0
    assert changed_flag_keys(numeric, Snapshot(data)) == []


def test_time_window_offset() -> None:
    data = _vector_snapshot()
    window = data["flags"]["microsecond-window"]["rules"][0]["timeWindow"]
    for offset in ["+08:60", "-24:00"]:
        window["start"] = "2026-01-01T00:00:00" + offset
        with pytest.raises(ValueError, match="time window start"):
            Snapshot(data)
    window["start"] = "2026-01-01T00:00:00+09:00"
    Snapshot(data)


def test_malformed_scalar_types_are_not_coerced() -> None:
    data = _vector_snapshot()
    data["revision"] = "42"
    with pytest.raises(ValueError):
        Snapshot(data)

    data = _vector_snapshot()
    data["flags"]["rollout"]["enabled"] = "true"
    with pytest.raises(ValueError):
        Snapshot(data)

    data = _vector_snapshot()
    data["generatedAt"] = 1
    with pytest.raises(ValueError):
        Snapshot(data)

    data = _vector_snapshot()
    data["generatedAt"] = "2026-02-30T00:00:00Z"
    with pytest.raises(ValueError):
        Snapshot(data)

    data = _vector_snapshot()
    data["generatedAt"] = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    with pytest.raises(ValueError, match="too far in the future"):
        Snapshot(data)

    data = _vector_snapshot()
    data["integrity"] = {"signature": "AA=="}
    with pytest.raises(ValueError, match="signed snapshot requires generated at"):
        Snapshot(data)

    data = _vector_snapshot()
    data["revision"] = 1 << 53
    with pytest.raises(ValueError):
        Snapshot(data)

    data = _vector_snapshot()
    data["flags"]["disabled"]["variants"]["one"] = 1 << 53
    with pytest.raises(ValueError):
        Snapshot(data)


def test_seal_validates_before_signing() -> None:
    data = _vector_snapshot()
    data["revision"] = 0
    with pytest.raises(ValueError):
        seal_snapshot(data)


def test_unknown_and_duplicate_fields_are_rejected() -> None:
    data = _vector_snapshot()
    data["unknown"] = True
    with pytest.raises(ValueError, match="unknown"):
        Snapshot(data)

    payload = json.dumps(_vector_snapshot()).replace(
        '"project": "conformance"',
        '"project": "other", "project": "conformance"',
        1,
    )
    with pytest.raises(ValueError, match="duplicate"):
        Snapshot.from_json(payload)

    nested = '{"project":' + "[" * 129 + "0" + "]" * 129 + "}"
    with pytest.raises(ValueError, match="nesting exceeds depth 128"):
        Snapshot.from_json(nested)

    with pytest.raises(ValueError, match="Unicode surrogate"):
        Snapshot.from_json('{"project":"\\ud800"}')
    with pytest.raises(UnicodeDecodeError):
        Snapshot.from_json(b'{"project":"\xff"}')


def test_very_long_prerequisite_chain_stops_at_protocol_depth() -> None:
    data = _vector_snapshot()
    flags = {}
    for index in range(4096):
        key = f"flag-{index}"
        flag = {
            "key": key,
            "type": "boolean",
            "enabled": True,
            "offVariant": "off",
            "variants": {"off": False},
        }
        if index + 1 < 4096:
            flag["prerequisites"] = [
                {"flagKey": f"flag-{index + 1}", "variant": "off"}
            ]
        flags[key] = flag
    data["flags"] = flags
    with pytest.raises(ValueError, match="prerequisite chain.*exceeds depth 64"):
        Snapshot(data)


def test_high_shared_prerequisite_dag_uses_completed_memo() -> None:
    data = _vector_snapshot()
    flags: dict[str, dict] = {}
    for key in ("a-0", "b-0"):
        flags[key] = _boolean_flag(key)
    for level in range(1, 23):
        dependencies = (f"a-{level - 1}", f"b-{level - 1}")
        flags[f"a-{level}"] = _boolean_flag(f"a-{level}", dependencies)
        flags[f"b-{level}"] = _boolean_flag(f"b-{level}", dependencies)
    data["flags"] = flags
    snapshot = Snapshot(data)

    started = time.monotonic()
    result = snapshot.evaluate("a-22", False)
    assert time.monotonic() - started < 1.0
    assert result.value is True
    assert result.variant == "on"


def test_programmatic_snapshot_rejects_shared_object_graph_over_node_budget() -> None:
    shared: object = [0]
    for _ in range(17):
        shared = [shared, shared]
    data = _vector_snapshot()
    data["flags"]["large-object"] = {
        "key": "large-object",
        "type": "object",
        "enabled": True,
        "offVariant": "value",
        "variants": {"value": shared},
    }

    with pytest.raises(ValueError, match="JSON node budget 100000"):
        Snapshot(data)


def test_repeated_segment_rules_match_the_segment_once_per_evaluation() -> None:
    data = _vector_snapshot()
    data["segments"]["heavy"] = {
        "key": "heavy",
        "conditions": [
            {"attribute": "segment", "operator": "equals", "value": True}
            for _ in range(100)
        ],
    }
    flag = _boolean_flag("segment-heavy")
    flag["rules"] = [
        {
            "id": f"rule-{index}",
            "segment": "heavy",
            "conditions": [
                {"attribute": "rule", "operator": "equals", "value": True}
            ],
            "serve": {"variant": "on"},
        }
        for index in range(100)
    ]
    data["flags"]["segment-heavy"] = flag
    snapshot = Snapshot(data)

    class CountingContext(dict[str, object]):
        reads = 0

        def __getitem__(self, key: str) -> object:
            self.reads += 1
            return super().__getitem__(key)

        def get(self, key: str, default: object = None) -> object:
            self.reads += 1
            return super().get(key, default)

    context = CountingContext(segment=True, rule=False)
    result = snapshot.evaluate("segment-heavy", False, context)

    assert result.variant == "on"
    assert context.reads < 1_000


def _boolean_flag(key: str, dependencies: tuple[str, ...] = ()) -> dict:
    flag = {
        "key": key,
        "type": "boolean",
        "enabled": True,
        "offVariant": "on",
        "variants": {"on": True},
    }
    if dependencies:
        flag["prerequisites"] = [
            {"flagKey": dependency, "variant": "on"}
            for dependency in dependencies
        ]
    return flag


def _vector_snapshot() -> dict:
    vectors = json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )
    return copy.deepcopy(vectors["snapshot"])
