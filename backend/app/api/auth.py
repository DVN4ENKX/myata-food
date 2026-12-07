from __future__ import annotations

import time
from collections import defaultdict
from datetime import UTC, datetime
from threading import Lock

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, client_ip
from app.core.config import settings
from app.core.security import (
    create_access_token,
    create_ws_ticket,
    hash_password,
    verify_password,
)
from app.db.base import Role
from app.models.user import User
from app.schemas.user import (
    LoginRequest,
    PasswordChange,
    Token,
    UserRead,
)

router = APIRouter(prefix="/auth", tags=["auth"])

_failed_logins: dict[str, list[float]] = defaultdict(list)
_rate_lock = Lock()


def _prune(key: str, now: float, window: int) -> list[float]:
    cutoff = now - window
    recent = [ts for ts in _failed_logins.get(key, ()) if ts > cutoff]
    if recent:
        _failed_logins[key] = recent
    else:
        _failed_logins.pop(key, None)
    return recent


def _check_rate_limit(ip: str, username: str) -> None:
    limit = settings.login_rate_limit_attempts
    window = settings.login_rate_limit_window_seconds
    if limit <= 0 or window <= 0:
        return
    now = time.monotonic()
    with _rate_lock:
        user_hits = _prune(f"{ip}:{username}", now, window)
        ip_hits = _prune(f"ip:{ip}", now, window)
        if len(user_hits) >= limit or len(ip_hits) >= limit * 3:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Слишком много неудачных попыток входа. Попробуйте позже.",
            )


def _record_login_failure(ip: str, username: str) -> None:
    now = time.monotonic()
    with _rate_lock:
        _failed_logins[f"{ip}:{username}"].append(now)
        _failed_logins[f"ip:{ip}"].append(now)


def _clear_login_failures(ip: str, username: str) -> None:
    with _rate_lock:
        _failed_logins.pop(f"{ip}:{username}", None)


def reset_login_rate_limits() -> None:
    with _rate_lock:
        _failed_logins.clear()


@router.post("/login", response_model=Token)
def login(payload: LoginRequest, request: Request, db: DbSession) -> Token:
    ip = client_ip(request)
    _check_rate_limit(ip, payload.username)

    user = db.execute(select(User).where(User.username == payload.username)).scalar_one_or_none()
    if user is None or not user.is_active:
        _record_login_failure(ip, payload.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Неверный логин или пароль"
        )

    if payload.pin:
        ok = user.pin_hash is not None and verify_password(payload.pin, user.pin_hash)
    else:
        ok = verify_password(payload.password, user.hashed_password)

    if not ok:
        _record_login_failure(ip, payload.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Неверный логин или пароль"
        )

    _clear_login_failures(ip, payload.username)
    user.last_login_at = datetime.now(UTC)
    db.commit()
    db.refresh(user)
    return Token(
        access_token=create_access_token(user.id, token_version=user.token_version or 0),
        user=UserRead.model_validate(user),
    )


@router.get("/me", response_model=UserRead)
def me(user: CurrentUser) -> User:
    return user


@router.post("/ws-ticket")
def issue_ws_ticket(user: CurrentUser) -> dict:
    """Short-lived ticket for WebSocket authentication (keeps access JWTs out of query strings)."""
    return {
        "ticket": create_ws_ticket(user.id, token_version=user.token_version or 0),
        "expires_in": 60,
    }


@router.post("/change-password")
def change_password(
    payload: PasswordChange,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    if not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Текущий пароль неверен")

    user.hashed_password = hash_password(payload.new_password)
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    return {
        "ok": True,
        "access_token": create_access_token(user.id, token_version=user.token_version),
    }


PERMISSION_DEFAULTS: dict[str, dict[str, bool]] = {
    Role.owner: {
        "can_manage_menu": True,
        "can_manage_hall": True,
        "can_manage_orders": True,
        "can_manage_users": True,
        "can_view_reports": True,
    },
    Role.admin: {
        "can_manage_menu": True,
        "can_manage_hall": True,
        "can_manage_orders": True,
        "can_manage_users": True,
        "can_view_reports": True,
    },
    Role.manager: {
        "can_manage_menu": True,
        "can_manage_hall": True,
        "can_manage_orders": True,
        "can_manage_users": False,
        "can_view_reports": True,
    },
    Role.waiter: {
        "can_manage_menu": False,
        "can_manage_hall": False,
        "can_manage_orders": True,
        "can_manage_users": False,
        "can_view_reports": False,
    },
}


@router.get("/roles")
def list_roles() -> list[dict]:
    return [
        {
            "value": role.value,
            "label": label,
            "permissions": PERMISSION_DEFAULTS[role],
        }
        for role, label in (
            (Role.owner, "Владелец"),
            (Role.admin, "Администратор"),
            (Role.manager, "Менеджер"),
            (Role.waiter, "Официант"),
        )
    ]
