from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .config import Mode


class ProviderState(str, Enum):
    NOT_READY = "NOT_READY"
    READY = "READY"
    STALE = "STALE"
    STOPPING = "STOPPING"


class SnapshotSource(str, Enum):
    NONE = ""
    INITIAL = "initial"
    CACHE = "cache"
    ENDPOINT = "endpoint"


@dataclass(frozen=True)
class Diagnostics:
    state: ProviderState
    mode: Mode
    project: str
    environment: str
    revision: int = 0
    etag: str = ""
    snapshot_source: SnapshotSource = SnapshotSource.NONE
    loaded_at: datetime | None = None
    last_refresh_at: datetime | None = None
    last_error: str = ""
    last_error_at: datetime | None = None
    last_error_operation: str = ""
    sse_connected: bool = False
    last_sse_event_at: datetime | None = None
