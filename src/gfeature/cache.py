from __future__ import annotations

import base64
import errno
import hashlib
import os
import re
import stat as stat_module
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from .config import Config
from .revision import same_revision
from .snapshot import Snapshot


class _RejectedCacheError(ValueError):
    pass


@dataclass(frozen=True)
class CacheState:
    epoch: str = ""
    empty_revision: int = 0


def cache_state(config: Config) -> CacheState:
    if config.cache_dir is None:
        return CacheState()
    directory = _state_dir(config)
    try:
        markers = list(directory.iterdir())
    except FileNotFoundError:
        return CacheState()
    try:
        epoch = (directory / "epoch").read_text(encoding="ascii")
    except FileNotFoundError:
        epoch = ""
    else:
        if re.fullmatch(r"[A-Z2-7]{26,64}", epoch) is None:
            raise ValueError("invalid snapshot cache epoch")
    floor = 0
    for marker in markers:
        if marker.name.startswith("empty-"):
            suffix = marker.name.removeprefix("empty-")
            if re.fullmatch(r"[0-9]{1,16}", suffix) is None or not 0 < int(suffix) < 2**53 or not marker.is_file():
                raise ValueError("invalid snapshot cache empty-view revision")
            floor = max(floor, int(suffix))
    return CacheState(epoch, floor)


def persist_invalidation(config: Config, state: CacheState, revision: int = 0) -> CacheState:
    if revision:
        updated = CacheState(state.epoch, max(state.empty_revision, revision))
        name, content = f"empty-{revision}", b""
    else:
        epoch = base64.b32encode(os.urandom(16)).decode("ascii").rstrip("=")
        updated = CacheState(epoch, state.empty_revision)
        name, content = "epoch", epoch.encode("ascii")
    if config.cache_dir is None or updated == state:
        return updated
    directory = _state_dir(config)
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".marker-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / name)
        _sync_directory(directory)
        _sync_directory(directory.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return updated


def load_cache(
    config: Config, trusted_keys: Mapping[str, object], state: CacheState | None = None,
) -> tuple[Snapshot, datetime] | None:
    if config.cache_dir is None:
        return None
    state = cache_state(config) if state is None else state
    path = _cache_path(config, state)
    if not path.exists():
        path = path.parent / f"{_safe(config.project)}-{_safe(config.environment)}.json"
        if len(os.fsencode(path.name)) > 255:
            return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            stat = os.fstat(stream.fileno())
            if not stat_module.S_ISREG(stat.st_mode):
                raise OSError("cache path must be a regular file")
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
            snapshot._verify_delivered_integrity(trusted_keys, config.require_signed_snapshots)
            if (
                snapshot.project != config.project
                or snapshot.environment != config.environment
            ):
                raise ValueError("cache snapshot scope mismatch")
        except ValueError as error:
            raise _RejectedCacheError(str(error)) from error
        if snapshot.revision <= state.empty_revision:
            return None
        modified_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        generated_at = snapshot.generated_at
        return snapshot, min(modified_at, generated_at) if generated_at else modified_at
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise OSError("cache path must not be a symbolic link") from error
        raise


def save_cache(
    config: Config, snapshot: Snapshot, trusted_keys: Mapping[str, object],
    state: CacheState | None = None,
) -> None:
    if config.cache_dir is None:
        return
    snapshot._verify_delivered_integrity(trusted_keys, config.require_signed_snapshots)
    if snapshot.project != config.project or snapshot.environment != config.environment:
        raise ValueError("snapshot cache scope mismatch")
    state = cache_state(config) if state is None else state
    if snapshot.revision <= state.empty_revision:
        return
    path = _cache_path(config, state)
    directory = path.parent
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    payload = snapshot.to_json()
    if len(payload) > config.max_payload_bytes:
        raise ValueError(f"snapshot exceeds {config.max_payload_bytes} bytes")
    with _exclusive_lock(path.with_suffix(".json.lock")):
        try:
            current = load_cache(config, trusted_keys, state)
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
                if path.exists():
                    return
                payload = persisted.to_json()
                stored_at = current[1].timestamp()
        descriptor, temporary = tempfile.mkstemp(prefix=".gfeature-", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(stream.fileno(), 0o640)
                else:
                    os.chmod(temporary, 0o640)
                if stored_at is not None:
                    try:
                        os.utime(stream.fileno(), (stored_at, stored_at))
                    except (NotImplementedError, TypeError):
                        os.utime(temporary, (stored_at, stored_at))
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            _sync_directory(directory)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _cache_name(config: Config) -> str:
    if all(re.fullmatch(r"[a-z0-9]{1,80}", part) for part in (config.project, config.environment)):
        return f"{config.project}-{config.environment}.json"
    project = config.project.encode()
    digest = hashlib.sha256(str(len(project)).encode() + b":" + project + config.environment.encode()).hexdigest()
    return f"python.{digest}.json"


def _state_dir(config: Config) -> Path:
    assert config.cache_dir is not None
    project = config.project.encode()
    scope = str(len(project)).encode() + b":" + project + config.environment.encode()
    return Path(config.cache_dir) / f"{hashlib.sha256(scope).hexdigest()}.json.invalidations"


def _cache_path(config: Config, state: CacheState) -> Path:
    assert config.cache_dir is not None
    directory = _state_dir(config) / state.epoch if state.epoch else Path(config.cache_dir)
    return directory / _cache_name(config)


def _sync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o640)
    acquired = False
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("cache lock path must be a regular file")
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
