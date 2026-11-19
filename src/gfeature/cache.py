from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from .config import Config
from .revision import same_revision
from .snapshot import Snapshot


class _RejectedCacheError(ValueError):
    pass


def load_cache(
    config: Config, trusted_keys: Mapping[str, object]
) -> tuple[Snapshot, datetime] | None:
    if config.cache_dir is None:
        return None
    path = _cache_path(config)
    if not path.exists():
        path = Path(config.cache_dir) / f"{_safe(config.project)}-{_safe(config.environment)}.json"
        if len(os.fsencode(path.name)) > 255:
            return None
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if stat.st_size > config.max_payload_bytes:
                raise _RejectedCacheError(
                    f"cache exceeds {config.max_payload_bytes} bytes"
                )
            payload = stream.read(config.max_payload_bytes + 1)
        if len(payload) > config.max_payload_bytes:
            raise _RejectedCacheError(
                f"cache exceeds {config.max_payload_bytes} bytes"
            )
        try:
            snapshot = Snapshot.from_json(payload)
            snapshot.verify(trusted_keys, config.require_signed_snapshots)
            if (
                snapshot.project != config.project
                or snapshot.environment != config.environment
            ):
                raise ValueError("cache snapshot scope mismatch")
        except ValueError as error:
            raise _RejectedCacheError(str(error)) from error
        modified_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        generated_at = snapshot.generated_at
        return snapshot, min(modified_at, generated_at) if generated_at else modified_at
    except FileNotFoundError:
        return None


def save_cache(
    config: Config, snapshot: Snapshot, trusted_keys: Mapping[str, object]
) -> None:
    if config.cache_dir is None:
        return
    snapshot.verify(trusted_keys, config.require_signed_snapshots)
    if snapshot.project != config.project or snapshot.environment != config.environment:
        raise ValueError("snapshot cache scope mismatch")
    directory = Path(config.cache_dir)
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    payload = snapshot.to_json()
    if len(payload) > config.max_payload_bytes:
        raise ValueError(f"snapshot exceeds {config.max_payload_bytes} bytes")
    with _exclusive_lock(_lock_path(config)):
        try:
            current = load_cache(config, trusted_keys)
        except _RejectedCacheError:
            current = None
        stored_at = None
        if current is not None:
            persisted = current[0]
            if persisted.revision == snapshot.revision:
                if not same_revision(persisted, snapshot):
                    raise ValueError(
                        f"snapshot revision {snapshot.revision} changed immutable content"
                    )
            if persisted.revision >= snapshot.revision:
                if _cache_path(config).exists():
                    return
                payload = persisted.to_json()
                stored_at = current[1].timestamp()
        descriptor, temporary = tempfile.mkstemp(prefix=".gfeature-", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.chmod(temporary, 0o640)
                if stored_at is not None:
                    os.utime(temporary, (stored_at, stored_at))
                os.fsync(stream.fileno())
            os.replace(temporary, _cache_path(config))
            try:
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _cache_path(config: Config) -> Path:
    assert config.cache_dir is not None
    if all(re.fullmatch(r"[a-z0-9]{1,80}", part) for part in (config.project, config.environment)):
        return Path(config.cache_dir) / f"{config.project}-{config.environment}.json"
    project = config.project.encode()
    digest = hashlib.sha256(str(len(project)).encode() + b":" + project + config.environment.encode()).hexdigest()
    return Path(config.cache_dir) / f"python.{digest}.json"


def _lock_path(config: Config) -> Path:
    return _cache_path(config).with_suffix(".json.lock")


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o640)
    acquired = False
    try:
        if os.name == "nt":
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            _windows_lock(descriptor, unlock=False)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        acquired = True
        yield
    finally:
        try:
            if acquired:
                if os.name == "nt":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    _windows_lock(descriptor, unlock=True)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _windows_lock(descriptor: int, *, unlock: bool) -> None:
    import msvcrt

    locking = cast(
        Callable[[int, int, int], None], getattr(msvcrt, "locking")
    )
    mode = cast(int, getattr(msvcrt, "LK_UNLCK" if unlock else "LK_LOCK"))
    locking(descriptor, mode, 1)


def _safe(value: str) -> str:
    return value.replace("..", "_").replace("/", "_").replace("\\", "_")
