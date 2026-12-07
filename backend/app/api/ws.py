from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.api.deps import can
from app.core.security import decode_access_token
from app.db.session import SessionLocal
from app.models.user import User
from app.services import hall as hall_service
from app.services.ws import CH_KITCHEN, CH_OCCUPANCY, manager, ws_timestamp

router = APIRouter(tags=["ws"])

WS_POLICY_VIOLATION = 1008


def _can_subscribe(user: User) -> bool:
    return any(
        can(user, flag)
        for flag in ("can_manage_orders", "can_manage_hall", "can_view_reports")
    )


def _load_ws_user(token: str) -> User | None:
    payload = decode_access_token(token) if token else None
    if not payload or payload.get("type") not in ("access", "ws_ticket"):
        return None
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (TypeError, ValueError):
        return None

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
    finally:
        db.close()
    if user is None or not user.is_active:
        return None
    if int(payload.get("ver", 0)) != int(user.token_version or 0):
        return None
    if not _can_subscribe(user):
        return None
    return user


async def _authenticate(websocket: WebSocket) -> User | None:
    """Browsers cannot set headers on a WebSocket, so a short-lived ticket (or
    access JWT for legacy clients) may arrive as a query parameter."""
    token = websocket.query_params.get("ticket") or websocket.query_params.get("token") or ""
    if not token:
        header = websocket.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not token:
        return None
    return await asyncio.to_thread(_load_ws_user, token)


@router.websocket("/ws/{channel}")
async def websocket_endpoint(websocket: WebSocket, channel: str) -> None:
    if channel not in (CH_OCCUPANCY, CH_KITCHEN):
        await websocket.close(code=WS_POLICY_VIOLATION)
        return

    user = await _authenticate(websocket)
    if user is None:
        await websocket.close(code=WS_POLICY_VIOLATION)
        return

    await manager.connect(websocket, channel, role=user.role)
    try:
        await websocket.send_json(
            {
                "event": "connected",
                "data": {"channel": channel, "user": user.username, "at": ws_timestamp()},
            }
        )
        # prime the client with the current state
        if channel == CH_OCCUPANCY:
            await _send_snapshot(websocket, include_revenue=can(user, "can_view_reports"))

        while True:
            message = await websocket.receive_text()
            if message == "ping":
                await websocket.send_json({"event": "pong", "data": {"at": ws_timestamp()}})
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 - never let a socket crash the server
        pass
    finally:
        manager.disconnect(websocket)


def _build_snapshot(include_revenue: bool) -> dict:
    db = SessionLocal()
    try:
        tables = hall_service.list_tables(db, None, active_only=True)
        rows = hall_service.table_payloads(db, tables)
        summary_data = hall_service.summary(db, payloads=rows)
        if not include_revenue:
            summary_data = {**summary_data, "revenue_today": 0}
        return {
            "summary": summary_data,
            "tables": [
                {
                    "id": str(r["table"].id),
                    "name": r["table"].name,
                    "status": r["status"],
                    "hall": r["hall_name"],
                    "open_orders": r["open_orders"],
                    "order_total": r["order_total"],
                }
                for r in rows
            ],
        }
    finally:
        db.close()


async def _send_snapshot(websocket: WebSocket, *, include_revenue: bool = True) -> None:
    data = await asyncio.to_thread(_build_snapshot, include_revenue)
    await websocket.send_json({"event": "occupancy.snapshot", "data": data})


@router.get("/ws/health")
def ws_health() -> dict:
    return {"ok": True, "clients": manager.count, "at": ws_timestamp()}
