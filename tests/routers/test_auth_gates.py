"""Login gate over the whole HTTP surface.

Every route is either on the explicit public allow-list below (customer-facing
pages, login, health, webhooks) or must answer 401 to an anonymous caller.
Adding an endpoint without a login dependency fails
``test_public_surface_is_exactly_the_allow_list`` — decide consciously.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import Mount
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from restaurant_api.api.pos_auth import PosPrincipal, make_pos_token
from restaurant_api.config import get_settings
from restaurant_api.main import app
from restaurant_api.models import Employee, EmployeeRole, Store, Tenant

# (method, path) pairs anyone may call without logging in.
PUBLIC: set[tuple[str, str]] = {
    ("GET", "/"),
    ("GET", "/version"),
    ("GET", "/health"),
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("POST", "/admin/login"),
    ("POST", "/admin/logout"),
    ("POST", "/pos-auth/login"),
    ("GET", "/pos-auth/employees"),  # POS login screen name picker
    ("GET", "/stores"),  # POS store picker before login
    ("POST", "/line/webhook"),  # LINE signature-verified
    # customer menus (QR / kiosk / takeout pages)
    ("GET", "/menu/categories"),
    ("GET", "/menu/items"),
    ("GET", "/menu/items/{item_id}"),
    ("GET", "/menu/items/{item_id}/combo-components"),
    ("GET", "/menu/items/{item_id}/modifier-groups"),
    ("GET", "/menu/recommendations"),
    # QR table ordering (token-scoped)
    ("GET", "/t/{qr_token}/bill"),
    ("POST", "/t/{qr_token}/cart"),
    ("GET", "/t/{qr_token}/context"),
    # guest self-service
    ("POST", "/online-takeout"),
    ("GET", "/online-takeout/board"),
    ("POST", "/reservations"),
    ("POST", "/queue"),
    ("GET", "/queue/board"),
    ("PATCH", "/queue/{queue_id}/status"),  # guests may only abandon (tested below)
    ("POST", "/ugc/submissions"),
    # campaign wheel (customer side)
    ("GET", "/campaigns/{campaign_id}/poster"),
    ("GET", "/campaigns/{campaign_id}/qr.svg"),
    ("POST", "/campaigns/{campaign_id}/spin"),
    ("GET", "/campaigns/{campaign_id}/vouchers"),
    ("GET", "/campaigns/{campaign_id}/wheel"),
}


def _http_routes() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def walk(routes: Any) -> None:
        for r in routes:
            if isinstance(r, APIRoute):
                out.extend((m, r.path) for m in sorted(r.methods or ()) if m != "HEAD")
            elif isinstance(r, Mount):
                continue  # static front-end bundles, not API
            else:  # included sub-routers (FastAPI >= 0.14x wraps them)
                inner = (
                    getattr(r, "routes", None)
                    or getattr(getattr(r, "router", None), "routes", None)
                    or getattr(getattr(r, "original_router", None), "routes", None)
                )
                if inner:
                    walk(inner)

    walk(app.router.routes)
    return sorted(set(out))


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda _: str(uuid.uuid4()), path)


PROTECTED = [rp for rp in _http_routes() if rp not in PUBLIC]


def test_public_surface_is_exactly_the_allow_list() -> None:
    routes = set(_http_routes())
    assert routes >= PUBLIC, f"allow-list names missing routes: {PUBLIC - routes}"
    assert len(PROTECTED) >= 130  # sanity: the walker really found the routers


@pytest.mark.parametrize(("method", "path"), PROTECTED, ids=[f"{m} {p}" for m, p in PROTECTED])
async def test_protected_route_rejects_anonymous(
    anon_client: httpx.AsyncClient, method: str, path: str
) -> None:
    r = await anon_client.request(method, _concrete(path), json={})
    assert r.status_code == 401, f"{method} {path} → {r.status_code} {r.text[:200]}"


async def test_protected_route_rejects_forged_token(anon_client: httpx.AsyncClient) -> None:
    r = await anon_client.get(
        "/tables/floor",
        params={"store_id": str(uuid.uuid4())},
        headers={"Authorization": "Bearer forged.token"},
    )
    assert r.status_code == 401


# ── guest vs staff on the shared queue endpoint ─────────────────────────────


async def _join_queue(client: httpx.AsyncClient, store: Store) -> str:
    r = await client.post(
        "/queue",
        json={"store_id": str(store.id), "party_size": 2, "contact_name": "候位客"},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_guest_may_abandon_own_queue_entry_but_not_call(
    anon_client: httpx.AsyncClient, seed_store: Store, seed_tenant: Tenant
) -> None:
    from restaurant_api.api.deps import get_current_tenant_id

    app.dependency_overrides[get_current_tenant_id] = lambda: seed_tenant.id
    qid = await _join_queue(anon_client, seed_store)
    called = await anon_client.patch(f"/queue/{qid}/status", json={"status": "called"})
    assert called.status_code == 401
    left = await anon_client.patch(f"/queue/{qid}/status", json={"status": "abandoned"})
    assert left.status_code == 200, left.text


# ── POS staff may only clock themselves ─────────────────────────────────────


async def _employee(db: AsyncSession, tenant: Tenant, store: Store, name: str) -> Employee:
    emp = Employee(
        tenant_id=tenant.id,
        store_id=store.id,
        full_name=name,
        role=EmployeeRole.STAFF,
        hourly_wage=Decimal("190"),
        hired_on=date(2026, 1, 1),
    )
    db.add(emp)
    await db.flush()
    return emp


def _bearer(emp: Employee) -> dict[str, str]:
    assert emp.store_id is not None
    token = make_pos_token(
        PosPrincipal(employee_id=emp.id, store_id=emp.store_id, role=emp.role), get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


async def test_pos_staff_cannot_clock_in_someone_else(
    anon_client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store
) -> None:
    me = await _employee(db_session, seed_tenant, seed_store, "自己")
    other = await _employee(db_session, seed_tenant, seed_store, "別人")
    r = await anon_client.post(
        "/clock/in",
        json={"employee_id": str(other.id), "store_id": str(seed_store.id)},
        headers=_bearer(me),
    )
    assert r.status_code == 403, r.text
    ok = await anon_client.post(
        "/clock/in",
        json={"employee_id": str(me.id), "store_id": str(seed_store.id)},
        headers=_bearer(me),
    )
    assert ok.status_code == 201, ok.text


# ── live floor WebSocket ────────────────────────────────────────────────────


def test_floor_ws_rejects_anonymous_and_other_store() -> None:
    from starlette.testclient import TestClient  # WS needs the sync client; no DB touched

    store_id = uuid.uuid4()
    tc = TestClient(app)  # no lifespan: scheduler/DB never start
    denied = (WebSocketDisconnect, WebSocketDenialResponse)
    with pytest.raises(denied), tc.websocket_connect(f"/tables/ws?store_id={store_id}"):
        pass
    token = make_pos_token(
        PosPrincipal(employee_id=uuid.uuid4(), store_id=uuid.uuid4(), role="staff"),
        get_settings(),
    )
    url = f"/tables/ws?store_id={store_id}&token={token}"
    with pytest.raises(denied), tc.websocket_connect(url):
        pass
