from __future__ import annotations

import base64
import copy
import hashlib
from datetime import datetime, timezone
import hmac
from collections.abc import Mapping
from typing import Any

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .schema import normalize_snapshot
from .snapshot_shape import validate_snapshot_shape
from .validator import validate_json_value, validate_snapshot


def verify_integrity(
    snapshot: dict[str, Any],
    trusted_keys: Mapping[str, Any],
    require_signature: bool,
) -> None:
    integrity = snapshot.get("integrity")
    if integrity is None:
        if require_signature:
            raise ValueError("snapshot signature is required")
        return
    digest = hashlib.sha256(canonical_payload(snapshot)).digest()
    expected = digest.hex()
    if not hmac.compare_digest(expected, integrity["checksum"]):
        raise ValueError("snapshot checksum mismatch")
    signature_text = integrity.get("signature")
    if not signature_text:
        if require_signature:
            raise ValueError("snapshot signature is required")
        return
    key_id = integrity["keyId"]
    if key_id not in trusted_keys:
        raise ValueError(f"snapshot signing key {key_id!r} is not trusted")
    public_key = _public_key(trusted_keys[key_id])
    try:
        public_key.verify(base64.b64decode(signature_text, validate=True), digest)
    except InvalidSignature as error:
        raise ValueError("snapshot signature verification failed") from error


def seal_snapshot(
    snapshot: dict[str, Any],
    key_id: str = "",
    private_key: Ed25519PrivateKey | bytes | None = None,
) -> dict[str, Any]:
    validate_json_value(snapshot, "snapshot")
    validate_snapshot_shape(snapshot)
    result = normalize_snapshot(copy.deepcopy(snapshot))
    result.pop("integrity", None)
    if private_key is not None and "generatedAt" not in result:
        result["generatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    validate_snapshot(result)
    digest = hashlib.sha256(canonical_payload(result)).digest()
    integrity: dict[str, Any] = {
        "algorithm": "sha256",
        "canonicalization": "JCS",
        "checksum": digest.hex(),
    }
    if private_key is not None:
        if not isinstance(key_id, str) or not key_id:
            raise ValueError("private key requires key id")
        signing_key = (
            Ed25519PrivateKey.from_private_bytes(private_key)
            if isinstance(private_key, bytes)
            else private_key
        )
        integrity.update(
            {
                "keyId": key_id,
                "signatureAlgorithm": "ed25519",
                "signature": base64.b64encode(signing_key.sign(digest)).decode(),
            }
        )
    elif key_id:
        raise ValueError("key id requires a private key")
    result["integrity"] = integrity
    return result


def canonical_payload(snapshot: dict[str, Any]) -> bytes:
    validate_json_value(snapshot, "snapshot")
    payload = copy.deepcopy(snapshot)
    payload.pop("integrity", None)
    return rfc8785.dumps(payload)


def _public_key(value: Any) -> Ed25519PublicKey:
    if isinstance(value, Ed25519PublicKey):
        return value
    if isinstance(value, bytes) and len(value) == 32:
        return Ed25519PublicKey.from_public_bytes(value)
    raise ValueError("trusted Ed25519 public key must contain 32 bytes")
