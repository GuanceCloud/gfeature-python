from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol

from .integrity import canonical_payload
from .jsonutil import loads
from .snapshot import Snapshot


@dataclass(frozen=True)
class SnapshotCheckpoint:
    project: str
    environment: str
    revision: int
    fingerprint: str


class SnapshotRevisionGuard(Protocol):
    """Application-owned atomic durable snapshot high-water mark.

    Implementations accept higher checkpoints, idempotently accept an identical
    revision/fingerprint, and reject replay or same-revision content conflicts.
    The callback must return within an application-defined bounded deadline.
    """

    def check_and_advance(self, checkpoint: SnapshotCheckpoint) -> None:
        """Accept identical/higher checkpoints and reject replay or conflict."""


def checkpoint_for_snapshot(snapshot: Snapshot) -> SnapshotCheckpoint:
    document = loads(snapshot.to_json())
    if not isinstance(document, dict):
        raise ValueError("snapshot must be a JSON object")
    fingerprint = hashlib.sha256(canonical_payload(document)).hexdigest()
    return SnapshotCheckpoint(
        project=snapshot.project,
        environment=snapshot.environment,
        revision=snapshot.revision,
        fingerprint=fingerprint,
    )
