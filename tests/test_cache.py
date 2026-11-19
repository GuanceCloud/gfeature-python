from __future__ import annotations

import copy
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gfeature.cache import load_cache, save_cache
from gfeature.config import Config
from gfeature.integrity import seal_snapshot
from gfeature.snapshot import Snapshot


ROOT = Path(__file__).resolve().parents[1]


def test_verified_candidate_repairs_rejected_cache(tmp_path: Path) -> None:
    config = _config(tmp_path)
    cache = tmp_path / "conformance-test.json"
    cache.write_text("{not-json")
    rejected = cache.read_bytes()

    with pytest.raises(ValueError):
        load_cache(config, {})
    wrong_scope = Snapshot({**_snapshot(4, 4).data, "project": "other"})
    with pytest.raises(ValueError, match="scope mismatch"):
        save_cache(config, wrong_scope, {})
    assert cache.read_bytes() == rejected

    save_cache(config, _snapshot(4, 4), {})
    loaded = load_cache(config, {})
    assert loaded is not None and loaded[0].revision == 4


def test_newly_trusted_signed_candidate_repairs_untrusted_cache(
    tmp_path: Path,
) -> None:
    config = Config(
        project="conformance",
        environment="test",
        cache_dir=tmp_path,
        require_signed_snapshots=True,
    )
    cache = tmp_path / "conformance-test.json"
    cache.write_bytes(_snapshot(3, 3).to_json())
    private_key = Ed25519PrivateKey.generate()
    trusted = {"primary": private_key.public_key()}
    signed = Snapshot(seal_snapshot(_snapshot(4, 4).data, "primary", private_key))

    with pytest.raises(ValueError, match="signature is required"):
        load_cache(config, trusted)
    save_cache(config, signed, trusted)

    loaded = load_cache(config, trusted)
    assert loaded is not None and loaded[0].revision == 4


def test_older_and_identical_revisions_do_not_replace_cache(tmp_path: Path) -> None:
    config = _config(tmp_path)
    revision3 = _snapshot(3, 3)
    save_cache(config, revision3, {})

    cache = tmp_path / "conformance-test.json"
    fixed_time = 1_704_067_200_000_000_000
    os.utime(cache, ns=(fixed_time, fixed_time))
    marker = cache.stat().st_mtime_ns
    expected = cache.read_bytes()

    save_cache(config, _snapshot(2, 2), {})
    save_cache(config, _snapshot(3, 3), {})

    assert cache.read_bytes() == expected
    assert cache.stat().st_mtime_ns == marker
    loaded = load_cache(config, {})
    assert loaded is not None and loaded[0].revision == 3

    with pytest.raises(ValueError, match="changed immutable content"):
        save_cache(config, _snapshot(3, 30), {})
    assert cache.read_bytes() == expected


def test_concurrent_writers_retain_highest_revision(tmp_path: Path) -> None:
    config = _config(tmp_path)
    save_cache(config, _snapshot(3, 3), {})
    barrier = Barrier(3)

    def write(snapshot: Snapshot) -> None:
        barrier.wait()
        save_cache(config, snapshot, {})

    with ThreadPoolExecutor(max_workers=2) as executor:
        older = executor.submit(write, _snapshot(2, 2))
        newer = executor.submit(write, _snapshot(4, 4))
        barrier.wait()
        older.result()
        newer.result()

    loaded = load_cache(config, {})
    assert loaded is not None and loaded[0].revision == 4


def _config(cache_dir: Path) -> Config:
    return Config(project="conformance", environment="test", cache_dir=cache_dir)


def test_scopes_with_identical_legacy_names_retain_independent_revisions(tmp_path: Path) -> None:
    configs = [
        Config(project="sales-eu", environment="prod", cache_dir=tmp_path),
        Config(project="sales", environment="eu-prod", cache_dir=tmp_path),
    ]
    for revision, config in enumerate(configs, 1):
        data = {**_snapshot(revision, 1).data, "project": config.project, "environment": config.environment}
        save_cache(config, Snapshot(data), {})
    for revision, config in enumerate(configs, 1):
        loaded = load_cache(config, {})
        assert loaded is not None and loaded[0].revision == revision


def _snapshot(revision: int, value: int) -> Snapshot:
    source = json.loads(
        (ROOT / "testdata/evaluator-v1/vectors.json").read_text()
    )["snapshot"]
    data = copy.deepcopy(source)
    data["revision"] = revision
    data["etag"] = f"snapshot-{revision}"
    data["flags"]["disabled"]["offVariant"] = "one"
    data["flags"]["disabled"]["variants"]["one"] = value
    return Snapshot(data)
