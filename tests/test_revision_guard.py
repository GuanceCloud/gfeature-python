from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from openfeature.evaluation_context import EvaluationContext

from metrics_fixture import make_provider
from gfeature.integrity import seal_snapshot
from gfeature import (
    Config,
    GFeatureProvider,
    Mode,
    Snapshot,
    SnapshotCheckpoint,
)
from gfeature.cache import save_cache
from gfeature.revision_guard import checkpoint_for_snapshot


ROOT = Path(__file__).resolve().parents[1]


class MemoryGuard:
    def __init__(self, checkpoint: SnapshotCheckpoint | None = None) -> None:
        self.checkpoint = checkpoint
        self.failure: Exception | None = None

    def check_and_advance(self, next_checkpoint: SnapshotCheckpoint) -> None:
        if self.failure is not None:
            raise self.failure
        current = self.checkpoint
        if current is not None and current.revision > next_checkpoint.revision:
            raise RuntimeError("snapshot revision regressed")
        if (
            current is not None
            and current.revision == next_checkpoint.revision
            and current.fingerprint != next_checkpoint.fingerprint
        ):
            raise RuntimeError("snapshot revision changed immutable content")
        if current is None or next_checkpoint.revision > current.revision:
            self.checkpoint = next_checkpoint


def test_checkpoint_uses_shared_jcs_fingerprint() -> None:
    vector = json.loads((ROOT / "testdata/integrity-v1/vector.json").read_text())
    checkpoint = checkpoint_for_snapshot(Snapshot(vector["snapshot"]))
    assert checkpoint.fingerprint == vector["expectedChecksum"]


def test_guard_blocks_replay_and_store_failure() -> None:
    current = _snapshot(8, 8)
    guard = MemoryGuard(checkpoint_for_snapshot(Snapshot(current)))
    replay = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=_snapshot(7, 7),
            snapshot_revision_guard=guard,
        )
    )
    with pytest.raises(Exception, match="revision guard"):
        replay.initialize(EvaluationContext())

    conflict = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=_snapshot(8, 80),
            snapshot_revision_guard=guard,
        )
    )
    with pytest.raises(Exception, match="immutable content"):
        conflict.initialize(EvaluationContext())

    guard.failure = RuntimeError("checkpoint store unavailable")
    unavailable = make_provider(
        Config(
            project="conformance",
            environment="test",
            initial_snapshot=current,
            snapshot_revision_guard=guard,
        )
    )
    with pytest.raises(Exception, match="checkpoint store unavailable"):
        unavailable.initialize(EvaluationContext())


def test_guard_advances_before_cache_install(tmp_path: Path) -> None:
    data = _snapshot(4, 4)
    cache_config = Config(
        project="conformance", environment="test", cache_dir=tmp_path
    )
    save_cache(cache_config, Snapshot(seal_snapshot(data)), {})
    guard = MemoryGuard()
    provider = make_provider(
        Config(
            project="conformance",
            environment="test",
            cache_dir=tmp_path,
            snapshot_revision_guard=guard,
        )
    )
    provider.initialize(EvaluationContext())
    assert guard.checkpoint is not None and guard.checkpoint.revision == 4
    provider.shutdown()


def test_guard_is_rejected_in_remote_mode() -> None:
    with pytest.raises(ValueError, match="only supported in local snapshot mode"):
        Config(
            project="remote",
            environment="test",
            endpoint="https://flags.example.test",
            mode=Mode.REMOTE_OFREP,
            snapshot_revision_guard=MemoryGuard(),
        )


def _snapshot(revision: int, value: int) -> dict:
    source = json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )["snapshot"]
    data = copy.deepcopy(source)
    data["revision"] = revision
    data["etag"] = f"snapshot-{revision}"
    data["flags"]["disabled"]["offVariant"] = "one"
    data["flags"]["disabled"]["variants"]["one"] = value
    return data
