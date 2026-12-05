"""Auth gate on the legacy ``/orders`` API and the ``/crm`` router.

Uses ``anon_client`` (real ``require_staff`` / ``require_admin``) — the shared
``client`` fixture overrides both, so it can't prove the gate. Covers:

* every ``/orders`` endpoint is 401 anonymously (enumerated from the router so a
  newly added endpoint can't slip through unlisted);
* admin cookie or POS bearer token is accepted; POS staff are store-scoped
  (cross-store create → 403, foreign-store order → 404, never confirming it exists);
* void is a sensitive action like refund (manager PIN / manager token / admin);
* the whole ``/crm`` router is admin-cookie-only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio  # type: ignore[import-not-found]
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from restaurant_api.api.auth import COOKIE_NAME, make_session_token
from restaurant_api.api.pos_auth import PosPrincipal, make_pos_token
from restaurant_api.config import get_settings
from restaurant_api.models import AuditLog, Employee, EmployeeRole, MenuItem, Store, Tenant
from restaurant_api.routers import crm as crm_router
from restaurant_api.routers import orders as orders_router
from restaurant_api.services.pin_security import hash_pin

pytestmark = pytest.mark.asyncio

_MANAGER_PIN = "246810"
_NIL = "00000000-0000-0000-0000-000000000001"


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────


def _admin() -> dict[str, str]:
    return {"Cookie": f"{COOKIE_NAME}={make_session_token(get_settings())}"}


def _bearer(emp: Employee) -> dict[str, str]:
    assert emp.store_id is not None
    token = make_pos_token(
        PosPrincipal(employee_id=emp.id, store_id=emp.store_id, role=emp.role), get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


async def _make_employee(
    db: AsyncSession, tenant: Tenant, store: Store, *, role: EmployeeRole, name: str
) -> Employee:
    e = Employee(
        tenant_id=tenant.id,
        store_id=store.id,
        full_name=name,
        role=role,
        hourly_wage=200,
        hired_on=date(2026, 1, 1),
        is_active=True,
        pin_hash=hash_pin(_MANAGER_PIN),
    )
    db.add(e)
    await db.flush()
    return e


@pytest_asyncio.fixture
async def staff(db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store) -> Employee:
    return await _make_employee(
        db_session, seed_tenant, seed_store, role=EmployeeRole.STAFF, name="店員"
    )


@pytest_asyncio.fixture
async def manager(db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store) -> Employee:
    return await _make_employee(
        db_session, seed_tenant, seed_store, role=EmployeeRole.MANAGER, name="店長員工"
    )


@pytest_asyncio.fixture
async def other_store(db_session: AsyncSession, seed_tenant: Tenant) -> Store:
    s = Store(
        tenant_id=seed_tenant.id,
        name="Other Store",
        address="Elsewhere",
        phone="02-1111-1111",
        opened_on=date(2026, 1, 1),
        is_active=True,
    )
    db_session.add(s)
    await db_session.flush()
    return s


@pytest_asyncio.fixture
async def other_manager(
    db_session: AsyncSession, seed_tenant: Tenant, other_store: Store
) -> Employee:
    return await _make_employee(
        db_session, seed_tenant, other_store, role=EmployeeRole.MANAGER, name="別店店長"
    )


def _order_body(store: Store, item: MenuItem) -> dict[str, Any]:
    return {
        "store_id": str(store.id),
        "order_no": f"A-{uuid.uuid4().hex[:8]}",
        "business_date": date.today().isoformat(),
        "opened_at": datetime.now(UTC).isoformat(),
        "lines": [{"menu_item_id": str(item.id), "qty": "1", "unit_price": "100"}],
        "payments": [{"method": "cash", "amount": "100"}],
    }


async def _admin_create(client: httpx.AsyncClient, store: Store, item: MenuItem) -> str:
    r = await client.post("/orders", json=_order_body(store, item), headers=_admin())
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _audit_rows(db: AsyncSession, oid: str, action: str) -> list[AuditLog]:
    return list(
        (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.target_id == uuid.UUID(oid), AuditLog.action == action
                )
            )
        ).scalars()
    )


# ──────────────────────────────────────────────────────────────────────────
# /orders — anonymous is 401 everywhere
# ──────────────────────────────────────────────────────────────────────────

_ORDER_ENDPOINTS = [
    ("POST", "/orders"),
    ("GET", f"/orders/{_NIL}"),
    ("POST", f"/orders/{_NIL}/close"),
    ("POST", f"/orders/{_NIL}/void"),
    ("POST", f"/orders/{_NIL}/refund"),
]


@pytest.mark.parametrize(("method", "path"), _ORDER_ENDPOINTS)
async def test_orders_endpoint_anonymous_is_401(
    anon_client: httpx.AsyncClient, method: str, path: str
) -> None:
    r = await anon_client.request(method, path, json={} if method == "POST" else None)

    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_every_orders_route_is_in_the_anonymous_401_list() -> None:
    """Guard: a new /orders endpoint must be added to ``_ORDER_ENDPOINTS`` (and so
    be proven gated). Compares the router's real routes with the list above."""

    def norm(path: str) -> str:
        return path.replace("{order_id}", _NIL)

    actual = {
        (m, norm(r.path))  # type: ignore[attr-defined]
        for r in orders_router.router.routes
        for m in r.methods  # type: ignore[attr-defined]
    }
    assert actual == set(_ORDER_ENDPOINTS)


async def test_garbage_credentials_are_401(anon_client: httpx.AsyncClient) -> None:
    r = await anon_client.get(
        f"/orders/{_NIL}",
        headers={"Authorization": "Bearer not.a.token", "Cookie": f"{COOKIE_NAME}=junk"},
    )
    assert r.status_code == 401


# ──────────────────────────────────────────────────────────────────────────
# /orders — admin cookie and POS token are accepted; POS is store-scoped
# ──────────────────────────────────────────────────────────────────────────


async def test_admin_cookie_can_create_and_fetch_any_store(
    anon_client: httpx.AsyncClient, seed_store: Store, other_store: Store, seed_menu_item: MenuItem
) -> None:
    for store in (seed_store, other_store):
        oid = await _admin_create(anon_client, store, seed_menu_item)
        r = await anon_client.get(f"/orders/{oid}", headers=_admin())
        assert r.status_code == 200
        assert r.json()["store_id"] == str(store.id)


async def test_pos_token_same_store_can_create_and_fetch(
    anon_client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, staff: Employee
) -> None:
    r = await anon_client.post(
        "/orders", json=_order_body(seed_store, seed_menu_item), headers=_bearer(staff)
    )
    assert r.status_code == 201, r.text

    got = await anon_client.get(f"/orders/{r.json()['id']}", headers=_bearer(staff))
    assert got.status_code == 200


async def test_pos_token_cross_store_create_is_403(
    anon_client: httpx.AsyncClient, other_store: Store, seed_menu_item: MenuItem, staff: Employee
) -> None:
    r = await anon_client.post(
        "/orders", json=_order_body(other_store, seed_menu_item), headers=_bearer(staff)
    )

    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"


async def test_pos_token_cannot_see_other_stores_order_404(
    anon_client: httpx.AsyncClient,
    other_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
) -> None:
    oid = await _admin_create(anon_client, other_store, seed_menu_item)

    foreign = await anon_client.get(f"/orders/{oid}", headers=_bearer(staff))
    missing = await anon_client.get(f"/orders/{uuid.uuid4()}", headers=_bearer(staff))

    assert foreign.status_code == 404
    # Indistinguishable from a truly missing order: same status and error code.
    assert missing.status_code == 404
    assert foreign.json()["error"]["code"] == missing.json()["error"]["code"]


async def test_pos_token_cannot_close_other_stores_order_404(
    anon_client: httpx.AsyncClient,
    other_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
) -> None:
    oid = await _admin_create(anon_client, other_store, seed_menu_item)

    r = await anon_client.post(f"/orders/{oid}/close", json={}, headers=_bearer(staff))

    assert r.status_code == 404
    assert (await anon_client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "open"


async def test_foreign_store_manager_token_cannot_void_404(
    anon_client: httpx.AsyncClient,
    seed_store: Store,
    seed_menu_item: MenuItem,
    other_manager: Employee,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void", json={"reason": "x"}, headers=_bearer(other_manager)
    )

    assert r.status_code == 404
    assert (await anon_client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "open"


# ──────────────────────────────────────────────────────────────────────────
# /orders/{id}/void — sensitive, same gate as refund
# ──────────────────────────────────────────────────────────────────────────


async def test_void_by_staff_without_override_is_403_and_order_unchanged(
    anon_client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, staff: Employee
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void", json={"reason": "打錯單"}, headers=_bearer(staff)
    )

    assert r.status_code == 403
    assert (await anon_client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "open"


async def test_void_with_wrong_override_pin_is_403(
    anon_client: httpx.AsyncClient,
    seed_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
    manager: Employee,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void",
        json={"reason": "x", "override": {"employee_id": str(manager.id), "pin": "000000"}},
        headers=_bearer(staff),
    )

    assert r.status_code == 403
    assert (await anon_client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "open"


async def test_void_with_manager_override_pin_audits_manager(
    anon_client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
    manager: Employee,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void",
        json={"reason": "客人取消", "override": {"employee_id": str(manager.id), "pin": _MANAGER_PIN}},
        headers=_bearer(staff),
    )

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "voided"
    [row] = await _audit_rows(db_session, oid, "order.voided")
    assert row.actor_id == manager.id  # the authorizer, not the clerk who pressed the button
    assert row.after is not None and row.after["authorized_via"] == "override"
    assert row.reason == "客人取消"


async def test_void_with_manager_token_self_authorizes(
    anon_client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void", json={"reason": "重複開單"}, headers=_bearer(manager)
    )

    assert r.status_code == 200, r.text
    [row] = await _audit_rows(db_session, oid, "order.voided")
    assert row.actor_id == manager.id
    assert row.after is not None and row.after["authorized_via"] == "self"


async def test_admin_can_void_and_audit_actor_is_null(
    anon_client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)

    r = await anon_client.post(
        f"/orders/{oid}/void", json={"reason": "店長作廢"}, headers=_admin()
    )

    assert r.status_code == 200, r.text
    [row] = await _audit_rows(db_session, oid, "order.voided")
    # Shared-passcode admin has no employee row (audit_log.actor_id FK → employees).
    assert row.actor_id is None
    assert row.after is not None and row.after["authorized_via"] == "admin"


async def test_admin_can_refund_and_audit_actor_is_null(
    anon_client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
) -> None:
    oid = await _admin_create(anon_client, seed_store, seed_menu_item)
    assert (
        await anon_client.post(f"/orders/{oid}/close", json={}, headers=_admin())
    ).status_code == 200

    r = await anon_client.post(
        f"/orders/{oid}/refund", json={"reason": "客訴"}, headers=_admin()
    )

    assert r.status_code == 200, r.text
    assert r.json()["authorized_by"] is None
    assert r.json()["authorized_via"] == "admin"
    [row] = await _audit_rows(db_session, oid, "order.refunded")
    assert row.actor_id is None
    assert row.after is not None and row.after["authorized_via"] == "admin"


# ──────────────────────────────────────────────────────────────────────────
# /crm — the whole router is admin-cookie-only
# ──────────────────────────────────────────────────────────────────────────


def _crm_routes() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for r in crm_router.router.routes:
        path = r.path.replace("{customer_id}", _NIL).replace("{tag_id}", _NIL)  # type: ignore[attr-defined]
        path = path.replace("{note_id}", _NIL).replace("{task_id}", _NIL)
        out.extend((m, path) for m in sorted(r.methods))  # type: ignore[attr-defined]
    return out


_CRM_ROUTES = _crm_routes()


def test_crm_route_enumeration_is_not_empty() -> None:
    # Guards the parametrization below against silently collecting nothing.
    assert len(_CRM_ROUTES) >= 15
    assert ("POST", f"/crm/tags/{_NIL}/broadcast") in _CRM_ROUTES


@pytest.mark.parametrize(("method", "path"), _CRM_ROUTES)
async def test_every_crm_endpoint_anonymous_is_401(
    anon_client: httpx.AsyncClient, method: str, path: str
) -> None:
    r = await anon_client.request(method, path, json={} if method in {"POST", "PATCH"} else None)

    assert r.status_code == 401, f"{method} {path}: {r.status_code} {r.text}"


async def test_crm_broadcast_anonymous_is_401(anon_client: httpx.AsyncClient) -> None:
    r = await anon_client.post(
        f"/crm/tags/{_NIL}/broadcast", json={"text": "hi"}
    )
    assert r.status_code == 401


async def test_crm_pos_token_is_not_enough_401(
    anon_client: httpx.AsyncClient, manager: Employee
) -> None:
    """客戶個資 is 店長後台 only — even a manager's POS token doesn't open /crm."""
    r = await anon_client.get("/crm/tags", headers=_bearer(manager))
    assert r.status_code == 401


async def test_crm_admin_cookie_is_200(anon_client: httpx.AsyncClient) -> None:
    r = await anon_client.get("/crm/tags", headers=_admin())
    assert r.status_code == 200
    assert isinstance(r.json(), list)
