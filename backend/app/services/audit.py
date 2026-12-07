from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.models.user import AuditLog, User


def record_audit(
    db: Session,
    user: User | None,
    action: str,
    entity_type: str,
    entity_id: Any = None,
    payload: dict | None = None,
) -> None:
    """Append an entry to audit_log within the caller's transaction."""
    db.add(
        AuditLog(
            user_id=user.id if user else None,
            user_name=(user.full_name or user.username) if user else "system",
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            payload=json.dumps(payload or {}, ensure_ascii=False, default=str),
        )
    )
