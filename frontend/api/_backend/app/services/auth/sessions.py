"""Opaque server-side sessions stored as hashes.

The browser only receives a random token in an HttpOnly cookie. The database
stores SHA-256 hashes, so a database leak does not hand out live sessions.

When running on Vercel serverless (``VERCEL`` env var is set), instances do not
share a persistent SQLite disk across cold starts. In that mode the opaque token
also carries an HMAC-SHA256 signed user snapshot so a cold Lambda can rehydrate
the session and user row into ``/tmp`` without breaking signed-in UX.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from typing import Optional

from app.core.config import settings
from app.services.auth import db as store

_SESSION_DOMAIN = b"etr-vercel-session-v1:"


def _hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _vercel_mode() -> bool:
    return bool(os.environ.get("VERCEL"))


def _signing_key() -> bytes:
    raw = (
        settings.auth_session_secret
        or settings.ai_credentials_encryption_key
        or os.environ.get("VERCEL_PROJECT_ID")
        or settings.auth_app_base_url
        or "eng-to-russia-translator"
    )
    return hashlib.sha256(_SESSION_DOMAIN + raw.encode("utf-8")).digest()


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def _sign_vercel_token(user_id: str, expires_at: str) -> Optional[str]:
    row = store.find_user_by_id(user_id)
    if row is None:
        return None
    payload = {
        "uid": row["id"],
        "email": row["email"],
        "full_name": row["full_name"] or "",
        "picture_url": row["picture_url"] or "",
        "provider": row["provider"] or "password",
        "email_verified": bool(row["email_verified"]),
        "email_verified_at": row["email_verified_at"],
        "role": row["role"] or "student",
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
        "has_password": bool(row["password_hash"]),
        "exp": expires_at,
    }
    nonce = secrets.token_urlsafe(16)
    body = _b64u_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signed = f"{nonce}.{body}"
    sig = _b64u_encode(hmac.new(_signing_key(), signed.encode("ascii"), hashlib.sha256).digest())
    return f"{signed}.{sig}"


def _verify_vercel_token(token: str, now: str) -> Optional[dict]:
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None
    nonce, body, sig = parts
    if not nonce or not body or not sig:
        return None
    signed = f"{nonce}.{body}"
    expected = _b64u_encode(hmac.new(_signing_key(), signed.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64u_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or not payload.get("uid") or not payload.get("email"):
        return None
    exp = str(payload.get("exp") or "")
    if not exp or exp <= now:
        return None
    return payload


def create_session(user_id: str, user_agent: str = "", ip_address: str = "") -> str:
    expires_at = store.in_days(settings.auth_session_days)
    now = store.iso(store.utcnow())
    token = (_sign_vercel_token(user_id, expires_at) if _vercel_mode() else None) or secrets.token_urlsafe(32)
    with store.connect() as connection:
        connection.execute(
            """
            INSERT INTO sessions (id, user_id, created_at, expires_at, last_seen_at,
                                  user_agent, ip_address)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _hash(token),
                user_id,
                now,
                expires_at,
                now,
                (user_agent or "")[:300],
                (ip_address or "")[:64],
            ),
        )
    return token


def session_user(token: Optional[str]) -> Optional[dict]:
    """Resolve a cookie token to a user, expiring dead sessions on the way."""
    if not token:
        return None
    token_hash = _hash(token)
    now = store.iso(store.utcnow())
    with store.connect() as connection:
        row = connection.execute(
            """
            SELECT u.*, s.expires_at AS session_expires_at
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.id = ?
            """,
            (token_hash,),
        ).fetchone()
        if row is not None:
            if row["session_expires_at"] <= now:
                connection.execute("DELETE FROM sessions WHERE id = ?", (token_hash,))
                return None
            connection.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, token_hash)
            )
            connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            return store.row_to_user(row)

    if not _vercel_mode():
        return None

    payload = _verify_vercel_token(token, now)
    if payload is None:
        return None

    # Rehydrate user and session into this cold Lambda's /tmp SQLite DB.
    with store.connect() as connection:
        existing = connection.execute(
            "SELECT * FROM users WHERE id = ?", (payload["uid"],)
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                INSERT OR IGNORE INTO users
                    (id, email, full_name, picture_url, provider, password_hash,
                     email_verified, email_verified_at, role, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["uid"],
                    payload["email"],
                    payload.get("full_name") or "",
                    payload.get("picture_url") or "",
                    payload.get("provider") or "password",
                    "vercel_hydrated" if payload.get("has_password") else None,
                    1 if payload.get("email_verified") else 0,
                    payload.get("email_verified_at"),
                    payload.get("role") or "student",
                    payload.get("created_at") or now,
                    payload.get("last_login_at") or now,
                ),
            )
        connection.execute(
            """
            INSERT OR IGNORE INTO sessions
                (id, user_id, created_at, expires_at, last_seen_at, user_agent, ip_address)
            VALUES (?, ?, ?, ?, ?, '', '')
            """,
            (token_hash, payload["uid"], now, payload["exp"], now),
        )
        rehydrated = connection.execute(
            "SELECT * FROM users WHERE id = ?", (payload["uid"],)
        ).fetchone()
    if rehydrated is not None:
        return store.row_to_user(rehydrated)
    return {
        "id": payload["uid"],
        "email": payload["email"],
        "full_name": payload.get("full_name") or "",
        "picture_url": payload.get("picture_url") or "",
        "provider": payload.get("provider") or "password",
        "email_verified": bool(payload.get("email_verified")),
        "email_verified_at": payload.get("email_verified_at"),
        "role": payload.get("role") or "student",
        "created_at": payload.get("created_at") or now,
        "last_login_at": payload.get("last_login_at") or now,
        "has_password": bool(payload.get("has_password")),
    }


def revoke_session(token: Optional[str]) -> None:
    if not token:
        return
    with store.connect() as connection:
        connection.execute("DELETE FROM sessions WHERE id = ?", (_hash(token),))


def revoke_all_sessions(user_id: str) -> None:
    with store.connect() as connection:
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
