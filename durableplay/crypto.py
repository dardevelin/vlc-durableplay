"""Symmetric encryption + content-fingerprint salting.

The relay sees only:
  - signed Nostr events (sigs prove the host is who they say)
  - opaque ciphertext payloads (Fernet = AES-128-CBC + HMAC-SHA256)
  - a sha256-derived room tag

Anyone without the password cannot:
  - decrypt commands or position reports
  - learn which file is being played (the on-wire fingerprint is HMAC'd
    with the password, so it can't be reversed against a known-file index)

The password also acts as room access control: wrong password ⇒ payloads
fail to decrypt ⇒ peer simply ignores everything.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def derive_key(room_name: str, password: str) -> bytes:
    """Derive a Fernet key from room name + password via HKDF-SHA256.

    The room name acts as salt-ish context: same password across two
    different rooms produces different keys, so a leaked key from one
    session doesn't carry over.
    """
    ikm = password.encode("utf-8")
    info = b"durableplay-v1:" + room_name.strip().lower().encode("utf-8")
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"durableplay-salt-v1",
        info=info,
    ).derive(ikm)
    return base64.urlsafe_b64encode(raw)  # Fernet expects urlsafe-b64


def encrypt_payload(key: bytes, payload: dict) -> str:
    """Encrypt a JSON payload to a base64 token suitable for Nostr `content`."""
    f = Fernet(key)
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return f.encrypt(raw).decode("ascii")


def decrypt_payload(key: bytes, token: str) -> dict | None:
    """Returns the decrypted payload, or None if the password doesn't match."""
    f = Fernet(key)
    try:
        raw = f.decrypt(token.encode("ascii"))
    except InvalidToken:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def salted_fingerprint(content_fp_hex: str, key: bytes) -> str:
    """HMAC-SHA256 the raw content fingerprint with the room key.

    Without the password, this value is uncorrelatable to any known file.
    Two peers with the password and the same file will compute the same
    salted fingerprint and recognize each other.
    """
    raw_fp = bytes.fromhex(content_fp_hex)
    return hmac.new(key, raw_fp, hashlib.sha256).hexdigest()
