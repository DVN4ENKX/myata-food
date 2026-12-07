"""Comprehensive regression tests for all security, data-integrity, and API fixes."""
from __future__ import annotations

import os
import tempfile
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

# Isolate pytest runs onto a temporary SQLite database before importing app modules.
_TMP_DIR = Path(tempfile.mkdtemp(prefix="myata_pytest_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'test.db').as_posix()}"
os.environ["STORAGE_DIR"] = (_TMP_DIR / "storage").as_posix()
os.environ["SECRET_KEY"] = "pytest-secret-key-at-least-32-bytes-long"
os.environ["SEED_DEMO_DATA"] = "true"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.api.auth import _failed_logins, _rate_lock  # noqa: E402
from app.core.security import decrypt_secret, encrypt_secret  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.integration import IntegrationSetting  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.services.onec.exchange import validate_endpoint_url  # noqa: E402


@pytest.fixture(scope="module")
def client() -> TestClient:
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as tc:
        yield tc


@pytest.fixture(autouse=True)
def clear_rate_limiter():
    with _rate_lock:
        _failed_logins.clear()
    yield
    with _rate_lock:
        _failed_logins.clear()


def login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_secret_encryption_roundtrip():
    plain = "super-secret-1c-password"
    enc = encrypt_secret(plain)
    assert enc != plain
    assert enc.startswith("enc$v1$")
    assert decrypt_secret(enc) == plain
    # Legacy plaintext values remain readable for backward compatibility.
    assert decrypt_secret("legacy-plain") == "legacy-plain"
    assert decrypt_secret("") == ""


def test_validate_endpoint_url_blocks_bad_schemes_and_metadata():
    assert validate_endpoint_url("https://1c.example.com/base/hs/myata") == "https://1c.example.com/base/hs/myata"
    assert validate_endpoint_url("http://127.0.0.1:9999/hs/myata") == "http://127.0.0.1:9999/hs/myata"
    for bad in [
        "file:///etc/passwd",
        "ftp://1c.example.com/file",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
    ]:
        with pytest.raises(ValueError):
            validate_endpoint_url(bad)


def test_login_rate_limiter(client: TestClient):
    for _ in range(10):
        r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert r.status_code == 429


def test_privilege_escalation_blocked_and_password_revokes_token(client: TestClient):
    owner_h = login(client, "admin", "admin123")

    # Create an admin (non-owner) account with can_manage_users=True.
    r = client.post(
        "/api/admin/users",
        headers=owner_h,
        json={
            "username": "sec_admin",
            "password": "password123",
            "role": "admin",
            "full_name": "Sec Admin",
        },
    )
    assert r.status_code == 201, r.text
    sec_admin_id = r.json()["id"]
    admin_h = login(client, "sec_admin", "password123")

    # Non-owner admin cannot create an owner.
    r_esc = client.post(
        "/api/admin/users",
        headers=admin_h,
        json={"username": "rogue_owner", "password": "password123", "role": "owner"},
    )
    assert r_esc.status_code == 403

    # Non-owner admin cannot modify or deactivate the owner.
    users = client.get("/api/admin/users", headers=owner_h).json()
    owner_id = next(u["id"] for u in users if u["username"] == "admin")
    assert client.patch(f"/api/admin/users/{owner_id}", headers=admin_h, json={"full_name": "Hacked"}).status_code == 403
    assert client.delete(f"/api/admin/users/{owner_id}", headers=admin_h).status_code == 403

    # UserCreate requires username; UserUpdate validates email.
    assert (
        client.post(
            "/api/admin/users",
            headers=owner_h,
            json={"password": "password123", "role": "waiter"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/admin/users/{sec_admin_id}",
            headers=owner_h,
            json={"email": "not-an-email"},
        ).status_code
        == 422
    )

    # Changing own password revokes the old JWT via token_version bump.
    r_ch = client.post(
        "/api/auth/change-password",
        headers=admin_h,
        json={"current_password": "password123", "new_password": "newpassword123"},
    )
    assert r_ch.status_code == 200
    assert client.get("/api/auth/me", headers=admin_h).status_code == 401
    new_admin_h = login(client, "sec_admin", "newpassword123")
    assert client.get("/api/auth/me", headers=new_admin_h).status_code == 200

    # Clean up test user.
    assert client.delete(f"/api/admin/users/{sec_admin_id}", headers=owner_h).status_code == 200


def test_qr_preview_auth_and_duplicate_hall_and_waiter_qr_read(client: TestClient):
    # Unauthenticated access to /qr/preview is rejected.
    assert client.get("/api/admin/hall/qr/preview", params={"token": "demo-token"}).status_code == 401

    owner_h = login(client, "admin", "admin123")
    waiter_h = login(client, "waiter", "waiter123")

    # Waiter (FloorReader) can read QR endpoints and preview.
    assert client.get("/api/admin/hall/qr/preview", headers=waiter_h, params={"token": "demo-token"}).status_code == 200
    tables = client.get("/api/admin/hall/tables", headers=waiter_h).json()
    assert tables
    assert client.get(f"/api/admin/hall/tables/{tables[0]['id']}/qr.png", headers=waiter_h).status_code == 200

    # Duplicate hall name returns 409 instead of 500.
    r1 = client.post("/api/admin/hall/halls", headers=owner_h, json={"name": "Зал Дубликат Тест"})
    assert r1.status_code == 201
    hall_id = r1.json()["id"]
    r2 = client.post("/api/admin/hall/halls", headers=owner_h, json={"name": "Зал Дубликат Тест"})
    assert r2.status_code == 409
    assert client.delete(f"/api/admin/hall/halls/{hall_id}", headers=owner_h).status_code == 200


def test_upload_rejects_disguised_non_image(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    resp = client.post(
        "/api/admin/upload/image",
        headers=owner_h,
        files={"file": ("evil.jpg", b"<svg onload=alert(1)></svg>", "image/jpeg")},
    )
    assert resp.status_code == 415


def test_category_cycle_and_modifier_group_patch(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    c1 = client.post("/api/admin/menu/categories", headers=owner_h, json={"name": "Цикл A"}).json()
    c2 = client.post(
        "/api/admin/menu/categories",
        headers=owner_h,
        json={"name": "Цикл B", "parent_id": c1["id"]},
    ).json()

    # Setting c1's parent to its own descendant c2 must fail with 400.
    r_cyc = client.patch(f"/api/admin/menu/categories/{c1['id']}", headers=owner_h, json={"parent_id": c2["id"]})
    assert r_cyc.status_code == 400

    # Categories list reports dishes_count accurately.
    cats = client.get("/api/admin/menu/categories", headers=owner_h).json()
    assert any(c["dishes_count"] > 0 for c in cats)

    # Modifier group can be updated in place with PATCH without duplicating.
    mg = client.post(
        "/api/admin/menu/modifier-groups",
        headers=owner_h,
        json={
            "name": "Тестовая группа",
            "min_select": 0,
            "max_select": 1,
            "modifiers": [{"name": "Опция 1", "price_delta": 1000}],
        },
    )
    assert mg.status_code == 201
    mg_id = mg.json()["id"]
    before_count = len(client.get("/api/admin/menu/modifier-groups", headers=owner_h).json())
    mg_upd = client.patch(
        f"/api/admin/menu/modifier-groups/{mg_id}",
        headers=owner_h,
        json={
            "name": "Обновлённая группа",
            "max_select": 2,
            "modifiers": [
                {"name": "Опция 1+", "price_delta": 1500},
                {"name": "Опция 2", "price_delta": 2000},
            ],
        },
    )
    assert mg_upd.status_code == 200, mg_upd.text
    assert mg_upd.json()["name"] == "Обновлённая группа"
    assert len(mg_upd.json()["modifiers"]) == 2
    after_count = len(client.get("/api/admin/menu/modifier-groups", headers=owner_h).json())
    assert after_count == before_count

    # Clean up.
    client.delete(f"/api/admin/menu/modifier-groups/{mg_id}", headers=owner_h)
    client.delete(f"/api/admin/menu/categories/{c2['id']}", headers=owner_h)
    client.delete(f"/api/admin/menu/categories/{c1['id']}", headers=owner_h)


def test_order_money_units_state_guards_modifiers_and_onec_xml(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    waiter_h = login(client, "waiter", "waiter123")

    tables = client.get("/api/admin/hall/tables", headers=owner_h).json()
    table_id = tables[0]["id"]
    dishes = client.get("/api/admin/menu/dishes", headers=owner_h).json()
    groups = client.get("/api/admin/menu/modifier-groups", headers=owner_h).json()

    # Pick a dish with modifier groups attached (e.g. a coffee dish).
    dish_with_mods = next(d for d in dishes if d["modifier_groups"] and d["is_available"])
    attached_group = dish_with_mods["modifier_groups"][0]
    valid_mod = attached_group["modifiers"][0]
    attached_gids = {g["id"] for g in dish_with_mods["modifier_groups"]}
    foreign_mod = next(
        m for g in groups if g["id"] not in attached_gids for m in g["modifiers"]
    )

    # Create order with one valid modifier and one foreign modifier (foreign must be dropped).
    r_ord = client.post(
        "/api/admin/orders",
        headers=owner_h,
        json={
            "table_id": table_id,
            "guests_count": 2,
            "items": [
                {
                    "dish_id": dish_with_mods["id"],
                    "quantity": 1,
                    "modifiers": [
                        {"modifier_id": valid_mod["id"]},
                        {"modifier_id": foreign_mod["id"]},
                    ],
                }
            ],
        },
    )
    assert r_ord.status_code == 201, r_ord.text
    order = r_ord.json()
    order_id = order["id"]
    assert len(order["items"][0]["modifiers"]) == 1
    assert order["items"][0]["modifiers"][0]["modifier_id"] == valid_mod["id"]

    # Exceeding max_select for a group is rejected with 400.
    max_sel = attached_group["max_select"]
    if len(attached_group["modifiers"]) > max_sel:
        too_many = [{"modifier_id": m["id"]} for m in attached_group["modifiers"][: max_sel + 1]]
        r_bad = client.post(
            f"/api/admin/orders/{order_id}/items",
            headers=owner_h,
            json={"dish_id": dish_with_mods["id"], "quantity": 1, "modifiers": too_many},
        )
        assert r_bad.status_code == 400

    # Apply a 50 ruble discount; verify board order_total is in KOPECKS and net of discount.
    expected_gross_rub = Decimal(str(order["total_amount"]))
    r_disc = client.patch(
        f"/api/admin/orders/{order_id}",
        headers=owner_h,
        json={"total_discount": "50.00"},
    )
    assert r_disc.status_code == 200, r_disc.text
    expected_net_kopecks = int((expected_gross_rub - Decimal("50.00")) * 100)

    board_owner = client.get("/api/admin/occupancy/board", headers=owner_h).json()
    t_row = next(t for t in board_owner["tables"] if t["id"] == table_id)
    assert t_row["order_total"] == expected_net_kopecks

    # Waiter (without can_view_reports) sees revenue_today == 0.
    board_waiter = client.get("/api/admin/occupancy/board", headers=waiter_h).json()
    assert board_waiter["summary"]["revenue_today"] == 0

    # Closing the order freezes it (cannot advance, reopen, or add items).
    r_close = client.post(f"/api/admin/orders/{order_id}/status", headers=owner_h, json={"status": "closed"})
    assert r_close.status_code == 200
    assert client.post(f"/api/admin/orders/{order_id}/next-status", headers=owner_h).status_code == 400
    assert client.post(f"/api/admin/orders/{order_id}/status", headers=owner_h, json={"status": "new"}).status_code == 409
    assert (
        client.post(
            f"/api/admin/orders/{order_id}/items",
            headers=owner_h,
            json={"dish_id": dish_with_mods["id"], "quantity": 1},
        ).status_code
        == 409
    )

    # Verify 1C XML exports modifier price in rubles (not divided by 100 again) and net order total.
    r_prev = client.post(
        "/api/admin/integration/1c/export/preview",
        headers=owner_h,
        json={"categories": False, "dishes": False, "modifiers": False, "orders": True, "day_closes": False},
    )
    assert r_prev.status_code == 200, r_prev.text
    root = ET.fromstring(r_prev.json()["xml"])
    order_el = next(
        el for el in root.findall(".//ЗаказПокупателя") if el.attrib["Номер"] == order["order_number"]
    )
    assert Decimal(order_el.attrib["Итого"]) == expected_gross_rub - Decimal("50.00")
    mod_el = order_el.find(".//Модификатор")
    assert mod_el is not None
    expected_mod_rub = (Decimal(valid_mod["price_delta"]) / Decimal(100)).quantize(Decimal("0.01"))
    assert Decimal(mod_el.attrib["Цена"]) == expected_mod_rub

    # Preview does not mark exported_to_1c; real export does.
    order_uuid = uuid.UUID(order_id)
    with SessionLocal() as db:
        db_order = db.scalar(select(Order).where(Order.id == order_uuid))
        assert db_order is not None
        assert db_order.exported_to_1c is False

    r_exp = client.post(
        "/api/admin/integration/1c/export",
        headers=owner_h,
        json={"categories": False, "dishes": False, "modifiers": False, "orders": True, "day_closes": False},
    )
    assert r_exp.status_code == 200
    with SessionLocal() as db:
        db_order = db.scalar(select(Order).where(Order.id == order_uuid))
        assert db_order is not None and db_order.exported_to_1c is True


def test_onec_password_encrypted_at_rest_and_push_requires_permissions(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    waiter_h = login(client, "waiter", "waiter123")

    # Waiter cannot push 1C data or update 1C settings.
    assert (
        client.post(
            "/api/admin/integration/1c/push",
            headers=waiter_h,
            json={"items": [{"entity": "Справочник.НоменклатураГруппы", "external_id": "X1", "name": "X"}]},
        ).status_code
        == 403
    )

    # Updating 1C password stores encrypted ciphertext in DB, never plaintext.
    r_set = client.put(
        "/api/admin/integration/1c/settings",
        headers=owner_h,
        json={"password": "my-1c-secret-password"},
    )
    assert r_set.status_code == 200
    assert r_set.json()["password_masked"] != ""
    assert "my-1c-secret-password" not in r_set.text
    with SessionLocal() as db:
        row = db.scalar(select(IntegrationSetting))
        assert row is not None
        assert row.password.startswith("enc$v1$")
        assert decrypt_secret(row.password) == "my-1c-secret-password"

    # Bad SSRF metadata URL rejected.
    r_bad_url = client.put(
        "/api/admin/integration/1c/settings",
        headers=owner_h,
        json={"endpoint_url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert r_bad_url.status_code == 400


def test_reservation_overlap_rejected(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    tables = client.get("/api/admin/hall/tables", headers=owner_h).json()
    table_id = tables[-1]["id"]
    start = (datetime.now(UTC) + timedelta(hours=3)).replace(microsecond=0)

    r1 = client.post(
        "/api/admin/occupancy/reservations",
        headers=owner_h,
        json={
            "table_id": table_id,
            "guest_name": "Гость 1",
            "guests_count": 2,
            "reserved_at": start.isoformat(),
            "duration_minutes": 90,
        },
    )
    assert r1.status_code == 201, r1.text
    res_id = r1.json()["id"]

    # Overlapping booking on same table must be rejected with 409.
    r2 = client.post(
        "/api/admin/occupancy/reservations",
        headers=owner_h,
        json={
            "table_id": table_id,
            "guest_name": "Гость 2",
            "guests_count": 2,
            "reserved_at": (start + timedelta(minutes=30)).isoformat(),
            "duration_minutes": 60,
        },
    )
    assert r2.status_code == 409

    # Clean up.
    client.delete(f"/api/admin/occupancy/reservations/{res_id}", headers=owner_h)


def test_ws_ticket_auth_and_permission_enforcement(client: TestClient):
    owner_h = login(client, "admin", "admin123")
    t_resp = client.post("/api/auth/ws-ticket", headers=owner_h)
    assert t_resp.status_code == 200
    ticket = t_resp.json()["ticket"]

    with client.websocket_connect(f"/api/ws/occupancy?token={ticket}") as ws:
        hello = ws.receive_json()
        assert hello["event"] == "connected"
        msg = ws.receive_json()
        assert msg["event"] == "occupancy.snapshot"
        assert "summary" in msg["data"]

    # Create a user with zero permissions and verify WS rejects with 1008.
    r_u = client.post(
        "/api/admin/users",
        headers=owner_h,
        json={
            "username": "noperm_ws",
            "password": "password123",
            "role": "waiter",
            "can_view_reports": False,
            "can_manage_menu": False,
            "can_manage_orders": False,
            "can_manage_hall": False,
            "can_manage_users": False,
        },
    )
    assert r_u.status_code == 201
    uid = r_u.json()["id"]
    u_h = login(client, "noperm_ws", "password123")
    u_ticket = client.post("/api/auth/ws-ticket", headers=u_h).json()["ticket"]

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/api/ws/occupancy?token={u_ticket}") as ws:
            ws.receive_json()
    assert exc_info.value.code == 1008

    client.delete(f"/api/admin/users/{uid}", headers=owner_h)
