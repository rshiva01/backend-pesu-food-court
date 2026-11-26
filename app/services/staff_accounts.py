"""Staff credentials the admin hands out, and the vendor's own password change."""

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pyotp
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import rate_limit
from app.core.redis import get_redis
from app.core.security import encrypt_secret, hash_password, verify_password
from app.db.models import Session, StaffAccount, User
from app.services import audit

ISSUER = "PESU Food Court"
# No 0/o, 1/l/i: read aloud or copied off a screen without mix-ups.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
MIN_PASSWORD = 10


@dataclass
class Credentials:
    temp_password: str
    totp_secret: str
    otpauth_uri: str


def new_credentials(username: str) -> Credentials:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(12))  # ~59 bits
    temp = "-".join(raw[i : i + 3] for i in range(0, 12, 3))
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=ISSUER)
    return Credentials(temp, secret, uri)


async def apply_credentials(acct: StaffAccount, creds: Credentials) -> None:
    """Fresh temp password + authenticator key; must change password on next sign-in."""
    acct.password_hash = hash_password(creds.temp_password)
    acct.totp_secret_enc = encrypt_secret(creds.totp_secret)
    acct.must_change_password = True
    acct.failed_logins, acct.locked_until = 0, None
    await get_redis().delete(f"totp:last:{acct.user_id}")  # new key, old replay guard is moot


async def revoke_sessions(
    db: AsyncSession, user_id: uuid.UUID, keep: uuid.UUID | None = None
) -> None:
    q = update(Session).where(Session.user_id == user_id, Session.revoked_at.is_(None))
    if keep is not None:
        q = q.where(Session.id != keep)
    await db.execute(q.values(revoked_at=datetime.now(UTC)))


async def change_password(
    db: AsyncSession,
    user: User,
    acct: StaffAccount,
    current: str,
    new: str,
    session_id: uuid.UUID | None,
    ip: str,
) -> None:
    if not await rate_limit.hit(f"staff:pw:{user.id}", 10, 900):
        raise HTTPException(429, "Too many attempts. Try again later.")
    if not verify_password(acct.password_hash, current):
        raise HTTPException(400, "Current password is wrong")
    if len(new) < MIN_PASSWORD:
        raise HTTPException(422, f"Use at least {MIN_PASSWORD} characters")
    if new == current:
        raise HTTPException(422, "Pick a password different from the current one")
    if acct.username in new.lower():
        raise HTTPException(422, "Password must not contain your username")
    acct.password_hash = hash_password(new)
    acct.must_change_password = False
    await revoke_sessions(db, user.id, keep=session_id)  # sign out other devices
    audit.record(
        db,
        actor_id=user.id,
        actor_label=acct.username,
        action="auth.password_changed",
        entity=user.role.value,
        ip=ip,
    )
