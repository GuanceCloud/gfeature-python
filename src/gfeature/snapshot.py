from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .evaluator import evaluate, values_equal
from .integrity import verify_integrity
from .jsonutil import dumps, loads
from .resolution import Resolution
from .schema import normalize_snapshot
from .snapshot_shape import validate_snapshot_shape
from .validator import validate_json_value, validate_snapshot


class Snapshot:
    def __init__(self, source: Mapping[str, Any]):
        document = dict(source)
        validate_json_value(document, "snapshot")
        self._document = copy.deepcopy(document)
        validate_snapshot_shape(self._document)
        self._data = normalize_snapshot(copy.deepcopy(self._document))
        validate_snapshot(self._data)

    @classmethod
    def from_json(cls, payload: bytes | str) -> Snapshot:
        parsed = loads(payload)
        if not isinstance(parsed, dict):
            raise ValueError("snapshot must be a JSON object")
        return cls(parsed)

    @property
    def data(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    @property
    def project(self) -> str:
        return str(self._data["project"])

    @property
    def environment(self) -> str:
        return str(self._data["environment"])

    @property
    def revision(self) -> int:
        return int(self._data["revision"])

    @property
    def etag(self) -> str:
        return str(self._data.get("etag", ""))

    @property
    def generated_at(self) -> datetime | None:
        value = self._data.get("generatedAt")
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None

    def verify(
        self, trusted_keys: Mapping[str, Any], require_signature: bool
    ) -> None:
        verify_integrity(self._document, trusted_keys, require_signature)

    def _verify_delivered_integrity(
        self, trusted_keys: Mapping[str, Any], require_signature: bool
    ) -> None:
        integrity = self._document.get("integrity")
        if integrity is None and not require_signature:
            raise ValueError("snapshot integrity is required")
        if isinstance(integrity, dict) and not integrity.get("signature") and any(
            field in integrity for field in ("keyId", "signatureAlgorithm", "signature")
        ):
            raise ValueError("snapshot signature metadata requires a signature")
        self.verify(trusted_keys, require_signature)

    def evaluate(
        self,
        flag_key: str,
        default_value: Any,
        context: dict[str, Any] | None = None,
    ) -> Resolution:
        return evaluate(self._data, flag_key, default_value, context)

    def annotate_fallback(self, flag_key: str, result: Resolution) -> None:
        flag = self._data["flags"].get(flag_key)
        if not flag or not result.error_code:
            return
        version = flag.get("metadata", {}).get("gfeature.flag_version")
        if isinstance(version, str):
            result.metadata["gfeature.flag_version"] = version
        matches = [key for key, value in flag["variants"].items() if values_equal(value, result.value)]
        if len(matches) == 1:
            result.metadata["gfeature.fallback_variant"] = matches[0]

    def evaluate_at(
        self,
        flag_key: str,
        default_value: Any,
        context: dict[str, Any],
        now: datetime,
    ) -> Resolution:
        return evaluate(self._data, flag_key, default_value, context, now)

    def to_json(self) -> bytes:
        return dumps(self._document)
