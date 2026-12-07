from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt

from app.core.config import settings

_SECRET_PREFIX = "enc$v1$"


def hash_password(password: str) -> str:
    """PBKDF2-SHA256. Chosen over bcrypt to avoid native build issues."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 260_000)
    return f"pbkdf2_sha256$260000${salt.hex()}${dk.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    try:
        algorithm, iterations, salt_hex, hash_hex = hashed.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations)
        )
        return secrets.compare_digest(dk.hex(), hash_hex)
    except (ValueError, AttributeError):
        return False


def create_access_token(
    subject: str | uuid.UUID,
    expires_minutes: int | None = None,
    *,
    token_version: int = 0,
) -> str:
    expire = datetime.now(UTC) + timedelta(
        minutes=expires_minutes or settings.access_token_expire_minutes
    )
    payload = {
        "sub": str(subject),
        "exp": expire,
        "iat": datetime.now(UTC),
        "type": "access",
        "ver": token_version,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def create_ws_ticket(subject: str | uuid.UUID, *, token_version: int = 0, ttl_seconds: int = 60) -> str:
    """Short-lived token for WebSocket handshake so long-lived JWTs stay out of URLs/logs."""
    now = datetime.now(UTC)
    payload = {
        "sub": str(subject),
        "exp": now + timedelta(seconds=ttl_seconds),
        "iat": now,
        "type": "ws_ticket",
        "ver": token_version,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def decode_access_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except jwt.PyJWTError:
        return None


def generate_token(nbytes: int = 16) -> str:
    """URL-safe random token, used for table QR codes and guest sessions."""
    return secrets.token_urlsafe(nbytes)


def _derive_keys() -> tuple[bytes, bytes]:
    master = settings.secret_key.encode("utf-8")
    enc_key = hashlib.sha256(master + b":enc:v1").digest()
    mac_key = hashlib.sha256(master + b":mac:v1").digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: list[bytes] = []
    counter = 0
    while sum(len(b) for b in blocks) < length:
        blocks.append(
            hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        )
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a stored integration credential using HMAC-SHA256 CTR + Encrypt-then-MAC."""
    if not plaintext:
        return ""
    if plaintext.startswith(_SECRET_PREFIX):
        return plaintext
    enc_key, mac_key = _derive_keys()
    nonce = secrets.token_bytes(16)
    raw = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, stream, strict=True))
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")
    return f"{_SECRET_PREFIX}{blob}"


def decrypt_secret(stored: str) -> str:
    """Decrypt a secret stored by encrypt_secret(); passes legacy plaintext through."""
    if not stored:
        return ""
    if not stored.startswith(_SECRET_PREFIX):
        return stored
    try:
        blob = base64.urlsafe_b64decode(stored[len(_SECRET_PREFIX) :].encode("ascii"))
        if len(blob) < 16 + 32:
            return ""
        nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
        enc_key, mac_key = _derive_keys()
        expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = _keystream(enc_key, nonce, len(ct))
        raw = bytes(a ^ b for a, b in zip(ct, stream, strict=True))
        return raw.decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""
