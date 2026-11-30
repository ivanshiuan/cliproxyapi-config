"""POS 結帳綁會員 — bind a member to the bill, credit points at checkout.

Covers the four settlement points (``/checkout``, ``/pay`` final share,
counter ``/takeout``, online-takeout ``/collect``), idempotency, refund
claw-back, CRM timeline, the VIP dormancy job, and ``GET /customers/lookup``.

Every query is scoped to the seeded tenant / customer / order the test made.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from restaurant_api.api.auth import COOKIE_NAME, AdminPrincipal, make_session_token, require_admin
from restaurant_api.api.deps import get_current_tenant_id, get_db, get_line_messenger
from restaurant_api.api.pos_auth import PosPrincipal, make_pos_token
from restaurant_api.config import get_settings
from restaurant_api.integrations.line import LineMessage, StubLineMessenger
from restaurant_api.jobs.crm_followup import run_dormant_vip_followups
from restaurant_api.main import app
from restaurant_api.models import (
    AuditLog,
    Customer,
    CustomerPointsLedger,
    CustomerTask,
    CustomerTier,
    Employee,
    EmployeeRole,
    Order,
    OrderStatus,
    Referral,
    ReferralStatus,
    Store,
    Tenant,
)
from restaurant_api.routers import crm as crm_router
from restaurant_api.routers import customers as customers_router
from restaurant_api.services import pos_order_service

pytestmark = pytest.mark.asyncio


class _ExplodingMessenger(StubLineMessenger):
    async def push(self, line_user_id: str, message: LineMessage) -> None:
        raise RuntimeError("LINE is down")


# ──────────────────────────────────────────────────────────────────────────
# Fixtures / helpers
# ──────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def manager(db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store) -> Employee:
    # A REAL employee: audit_log.actor_id has an FK to employees.
    e = Employee(
        tenant_id=seed_tenant.id,
        store_id=seed_store.id,
        full_name="綁會員經理",
        role=EmployeeRole.MANAGER,
        hourly_wage=Decimal("200"),
        hired_on=date(2026, 1, 1),
    )
    db_session.add(e)
    await db_session.flush()
    return e


@pytest.fixture
def stub() -> StubLineMessenger:
    return StubLineMessenger()


def _bearer(emp: Employee) -> dict[str, str]:
    assert emp.store_id is not None
    token = make_pos_token(
        PosPrincipal(employee_id=emp.id, store_id=emp.store_id, role=emp.role), get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    manager: Employee,
    stub: StubLineMessenger,
) -> AsyncIterator[httpx.AsyncClient]:
    crm_router._mount()

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_tenant_id] = lambda: seed_tenant.id
    app.dependency_overrides[get_line_messenger] = lambda: stub
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=_bearer(manager)
    ) as ac:
        yield ac
    app.dependency_overrides.clear()


async def _member(
    db: AsyncSession,
    tenant: Tenant,
    *,
    name: str = "王大明",
    phone: str | None = None,
    tier: CustomerTier = CustomerTier.REGULAR,
    line: bool = False,
    deleted: bool = False,
) -> Customer:
    c = Customer(
        tenant_id=tenant.id,
        display_name=name,
        phone=phone if phone is not None else f"09{uuid.uuid4().int % 10**8:08d}",
        line_user_id=f"U{uuid.uuid4().hex[:16]}" if line else None,
        tier=tier,
        deleted_at=datetime.now(UTC) if deleted else None,
    )
    db.add(c)
    await db.flush()
    return c


async def _item(client: httpx.AsyncClient, store: Store, price: str) -> dict[str, Any]:
    r = await client.post(
        "/menu/items",
        json={
            "store_id": str(store.id),
            "sku": f"M{uuid.uuid4().hex[:6]}",
            "name": "品",
            "price": price,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _open(
    client: httpx.AsyncClient, store: Store, price: str = "1000", qty: str = "1"
) -> str:
    """Table + item + seated + one line -> session_id."""
    t = (
        await client.post(
            "/tables", json={"store_id": str(store.id), "name": f"M{uuid.uuid4().hex[:4]}"}
        )
    ).json()
    it = await _item(client, store, price)
    sess = (await client.post(f"/tables/{t['id']}/open", json={"party_size": 2})).json()
    r = await client.post(
        f"/tables/sessions/{sess['id']}/lines", json={"menu_item_id": it["id"], "qty": qty}
    )
    assert r.status_code == 201, r.text
    return sess["id"]


async def _bind(client: httpx.AsyncClient, sess: str, c: Customer) -> httpx.Response:
    return await client.post(f"/tables/sessions/{sess}/customer", json={"customer_id": str(c.id)})


async def _earn_rows(db: AsyncSession, order_id: str | uuid.UUID) -> list[CustomerPointsLedger]:
    return list(
        (
            await db.execute(
                select(CustomerPointsLedger).where(
                    CustomerPointsLedger.source_order_id == uuid.UUID(str(order_id)),
                    CustomerPointsLedger.reason == "order.earn",
                )
            )
        )
        .scalars()
        .all()
    )


async def _ledger_sum(db: AsyncSession, customer_id: uuid.UUID) -> Decimal:
    return (
        await db.execute(
            select(func.coalesce(func.sum(CustomerPointsLedger.delta), 0)).where(
                CustomerPointsLedger.customer_id == customer_id
            )
        )
    ).scalar_one()


async def _audits(db: AsyncSession, tenant: Tenant, action: str) -> list[AuditLog]:
    return list(
        (
            await db.execute(
                select(AuditLog).where(AuditLog.tenant_id == tenant.id, AuditLog.action == action)
            )
        )
        .scalars()
        .all()
    )


# ──────────────────────────────────────────────────────────────────────────
# Bind / unbind / swap
# ──────────────────────────────────────────────────────────────────────────


async def test_bind_unbind_swap_and_bill_shows_masked_member(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
    manager: Employee,
) -> None:
    sess = await _open(client, seed_store)
    a = await _member(
        db_session, seed_tenant, name="甲", phone="0912345678", tier=CustomerTier.GOLD
    )
    b = await _member(db_session, seed_tenant, name="乙", phone="0922333444")

    # Unbound bill -> customer null.
    bill = (await client.get(f"/tables/sessions/{sess}/order")).json()
    assert bill["customer"] is None and bill["customer_id"] is None

    r = await _bind(client, sess, a)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["customer_id"] == str(a.id)
    assert set(body["customer"]) == {"id", "display_name", "tier", "points_balance", "phone_masked"}
    assert body["customer"]["display_name"] == "甲"
    assert body["customer"]["tier"] == "gold"
    assert Decimal(body["customer"]["points_balance"]) == Decimal("0")
    assert body["customer"]["phone_masked"] == "0912-***-678"
    assert "0912345678" not in r.text

    # GET bill + quote both carry the member card.
    bill = (await client.get(f"/tables/sessions/{sess}/order")).json()
    assert bill["customer"]["id"] == str(a.id)
    quote = (await client.get(f"/tables/sessions/{sess}/quote")).json()
    assert quote["customer"]["id"] == str(a.id)
    assert quote["customer"]["phone_masked"] == "0912-***-678"

    # Swap to another member while OPEN.
    r = await _bind(client, sess, b)
    assert r.status_code == 200 and r.json()["customer"]["id"] == str(b.id)

    # Unbind (and unbinding again is a harmless no-op).
    r = await client.delete(f"/tables/sessions/{sess}/customer")
    assert r.status_code == 200 and r.json()["customer"] is None
    assert r.json()["customer_id"] is None
    assert (await client.delete(f"/tables/sessions/{sess}/customer")).status_code == 200

    bound = await _audits(db_session, seed_tenant, "pos.order.customer_bound")
    unbound = await _audits(db_session, seed_tenant, "pos.order.customer_unbound")
    assert len(bound) == 2 and len(unbound) == 1  # re-unbind wrote nothing
    assert {x.actor_id for x in bound + unbound} == {manager.id}
    assert bound[0].after is not None


async def test_bind_without_pos_principal_audits_actor_none(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store)
    a = await _member(db_session, seed_tenant)
    r = await client.post(
        f"/tables/sessions/{sess}/customer",
        json={"customer_id": str(a.id)},
        headers={"Authorization": "Bearer not-a-token"},
    )
    assert r.status_code == 200, r.text
    rows = await _audits(db_session, seed_tenant, "pos.order.customer_bound")
    assert len(rows) == 1 and rows[0].actor_id is None


async def test_bind_rejects_closed_checkout_and_swap_after_checkout(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store)
    a = await _member(db_session, seed_tenant)
    b = await _member(db_session, seed_tenant)
    assert (await _bind(client, sess, a)).status_code == 200
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200, co.text

    # Both bind-another and unbind are refused once the bill is settled.
    r1 = await _bind(client, sess, b)
    r2 = await client.delete(f"/tables/sessions/{sess}/customer")
    assert r1.status_code == 409 and r2.status_code == 409
    assert r1.json()["error"]["code"] == "CONFLICT"

    # The earn stayed with the original member.
    oid = co.json()["order"]["id"]
    rows = await _earn_rows(db_session, oid)
    assert [r.customer_id for r in rows] == [a.id]


async def test_bind_other_tenant_soft_deleted_and_unknown_member_404(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store)
    other = Tenant(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    db_session.add(other)
    await db_session.flush()
    foreign = await _member(db_session, other)
    gone = await _member(db_session, seed_tenant, deleted=True)

    for cid in (foreign.id, gone.id, uuid.uuid4()):
        r = await client.post(f"/tables/sessions/{sess}/customer", json={"customer_id": str(cid)})
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "NOT_FOUND"

    bill = (await client.get(f"/tables/sessions/{sess}/order")).json()
    assert bill["customer_id"] is None


# ──────────────────────────────────────────────────────────────────────────
# /checkout — points, totals, tiers
# ──────────────────────────────────────────────────────────────────────────


async def test_checkout_credits_points_lifetime_and_last_visit(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    assert c.last_visit_at is None
    await _bind(client, sess, c)

    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200, co.text
    body = co.json()
    assert Decimal(body["points_earned"]) == Decimal("10")  # 1000 / 100 x 1.0
    assert body["order"]["customer"]["id"] == str(c.id)
    assert Decimal(body["order"]["customer"]["points_balance"]) == Decimal("10")

    rows = await _earn_rows(db_session, body["order"]["id"])
    assert len(rows) == 1 and rows[0].delta == Decimal("10")
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10")
    assert c.lifetime_value == Decimal("1000")
    assert c.last_visit_at is not None
    assert c.last_visit_at.astimezone(UTC) == datetime.fromisoformat(
        body["order"]["closed_at"]
    ).astimezone(UTC)
    assert await _ledger_sum(db_session, c.id) == c.points_balance


async def test_checkout_gold_tier_doubles_points(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant, tier=CustomerTier.GOLD)
    await _bind(client, sess, c)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert Decimal(co.json()["points_earned"]) == Decimal("20")
    await db_session.refresh(c)
    assert c.points_balance == Decimal("20")


async def test_discount_reduces_points_base_and_service_charge_excluded(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    c1 = await _member(db_session, seed_tenant)
    sess = await _open(client, seed_store, "1000")
    await _bind(client, sess, c1)
    d = await client.post(
        f"/tables/sessions/{sess}/discount", json={"kind": "percent", "value": "0.1"}
    )
    assert d.status_code == 200, d.text
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert Decimal(co.json()["total"]) == Decimal("900")
    assert Decimal(co.json()["points_earned"]) == Decimal("9")  # 折後 900
    await db_session.refresh(c1)
    assert c1.lifetime_value == Decimal("900")

    c2 = await _member(db_session, seed_tenant)
    sess2 = await _open(client, seed_store, "1000")
    await _bind(client, sess2, c2)
    sc = await client.post(f"/tables/sessions/{sess2}/service-charge", json={"rate": "0.1"})
    assert Decimal(sc.json()["net"]) == Decimal("1100")
    co2 = await client.post(f"/tables/sessions/{sess2}/checkout", json={"tendered": "1100"})
    assert Decimal(co2.json()["total"]) == Decimal("1100")  # customer pays 服務費
    assert Decimal(co2.json()["points_earned"]) == Decimal("10")  # but it earns no points
    await db_session.refresh(c2)
    assert c2.lifetime_value == Decimal("1000")


async def test_checkout_without_member_touches_no_member_data(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
    stub: StubLineMessenger,
) -> None:
    bystander = await _member(db_session, seed_tenant, line=True)
    sess = await _open(client, seed_store, "1000")
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200, co.text
    body = co.json()
    assert Decimal(body["points_earned"]) == Decimal("0")
    assert body["order"]["customer"] is None and body["order"]["customer_id"] is None
    assert await _earn_rows(db_session, body["order"]["id"]) == []
    assert stub.sent_messages == []
    await db_session.refresh(bystander)
    assert bystander.points_balance == Decimal("0")
    assert bystander.last_visit_at is None
    assert await _ledger_sum(db_session, bystander.id) == Decimal("0")


async def test_double_checkout_does_not_double_credit(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    await _bind(client, sess, c)
    first = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert first.status_code == 200
    again = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert again.status_code == 409
    assert len(await _earn_rows(db_session, first.json()["order"]["id"])) == 1
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10")


async def test_settle_member_loyalty_is_idempotent(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    """Calling the settle step again on an already-credited order is a no-op
    (retry / double-tap safety) and reports the original amount."""
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    await _bind(client, sess, c)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    oid = uuid.UUID(co.json()["order"]["id"])

    order = (await db_session.execute(select(Order).where(Order.id == oid))).scalar_one()
    assert order.status == OrderStatus.CLOSED
    await db_session.refresh(c)
    snapshot = (c.points_balance, c.lifetime_value)

    for _ in range(2):
        again = await pos_order_service._settle_member_loyalty(
            db_session, order, closed_dt=datetime.now(UTC), messenger=None
        )
        assert again == Decimal("10")

    assert len(await _earn_rows(db_session, oid)) == 1
    await db_session.refresh(c)
    assert (c.points_balance, c.lifetime_value) == snapshot
    assert await _ledger_sum(db_session, c.id) == Decimal("10")


# ──────────────────────────────────────────────────────────────────────────
# /pay — split bill
# ──────────────────────────────────────────────────────────────────────────


async def test_partial_pay_credits_only_when_settled_and_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    await _bind(client, sess, c)

    p1 = await client.post(
        f"/tables/sessions/{sess}/pay", json={"amount": "400", "tendered": "400"}
    )
    assert p1.status_code == 200, p1.text
    assert p1.json()["closed"] is False
    assert Decimal(p1.json()["points_earned"]) == Decimal("0")
    await db_session.refresh(c)
    assert c.points_balance == Decimal("0") and c.last_visit_at is None
    assert await _ledger_sum(db_session, c.id) == Decimal("0")

    p2 = await client.post(
        f"/tables/sessions/{sess}/pay", json={"amount": "600", "tendered": "600"}
    )
    assert p2.status_code == 200, p2.text
    assert p2.json()["closed"] is True
    assert Decimal(p2.json()["points_earned"]) == Decimal("10")

    order = (
        await db_session.execute(
            select(Order).where(Order.tenant_id == seed_tenant.id, Order.customer_id == c.id)
        )
    ).scalar_one()
    assert len(await _earn_rows(db_session, order.id)) == 1
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10")
    assert c.lifetime_value == Decimal("1000")

    # A third payment on the settled session is refused and credits nothing.
    p3 = await client.post(f"/tables/sessions/{sess}/pay", json={"amount": "1", "tendered": "1"})
    assert p3.status_code == 409
    assert len(await _earn_rows(db_session, order.id)) == 1


# ──────────────────────────────────────────────────────────────────────────
# Counter takeout + online takeout
# ──────────────────────────────────────────────────────────────────────────


async def test_counter_takeout_with_member_credits_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    it = await _item(client, seed_store, "500")
    c = await _member(db_session, seed_tenant)
    r = await client.post(
        "/tables/takeout",
        json={
            "store_id": str(seed_store.id),
            "items": [{"menu_item_id": it["id"], "qty": "2"}],
            "tendered": "1000",
            "customer_id": str(c.id),
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert Decimal(body["points_earned"]) == Decimal("10")
    assert body["order"]["customer"]["id"] == str(c.id)
    assert len(await _earn_rows(db_session, body["order"]["id"])) == 1
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10") and c.lifetime_value == Decimal("1000")
    assert len(await _audits(db_session, seed_tenant, "pos.order.customer_bound")) == 1


async def test_counter_takeout_without_member_and_with_bad_member(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    it = await _item(client, seed_store, "500")
    base = {
        "store_id": str(seed_store.id),
        "items": [{"menu_item_id": it["id"], "qty": "1"}],
        "tendered": "500",
    }
    r = await client.post("/tables/takeout", json=base)
    assert r.status_code == 201, r.text
    assert Decimal(r.json()["points_earned"]) == Decimal("0")
    assert r.json()["order"]["customer"] is None
    assert await _earn_rows(db_session, r.json()["order"]["id"]) == []

    gone = await _member(db_session, seed_tenant, deleted=True)
    bad = await client.post("/tables/takeout", json={**base, "customer_id": str(gone.id)})
    assert bad.status_code == 404


async def test_online_takeout_collect_with_member_credits_once(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    it = await _item(client, seed_store, "300")
    c = await _member(db_session, seed_tenant, tier=CustomerTier.SILVER)
    created = (
        await client.post(
            "/online-takeout",
            json={
                "store_id": str(seed_store.id),
                "contact_name": "林小姐",
                "contact_phone": "0987654321",
                "items": [{"menu_item_id": it["id"], "qty": "2"}],
            },
        )
    ).json()
    oid = created["order"]["id"]
    assert created["order"]["customer_id"] is None

    r = await client.post(
        f"/online-takeout/{oid}/collect",
        json={"tendered": "600", "customer_id": str(c.id)},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert Decimal(body["points_earned"]) == Decimal("9")  # 600/100 x 1.5
    assert body["order"]["customer"]["id"] == str(c.id)
    assert len(await _earn_rows(db_session, oid)) == 1

    again = await client.post(f"/online-takeout/{oid}/collect", json={"tendered": "600"})
    assert again.status_code == 409
    assert len(await _earn_rows(db_session, oid)) == 1
    await db_session.refresh(c)
    assert c.points_balance == Decimal("9")


async def test_online_takeout_collect_without_member_earns_nothing(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
) -> None:
    it = await _item(client, seed_store, "300")
    created = (
        await client.post(
            "/online-takeout",
            json={
                "store_id": str(seed_store.id),
                "contact_name": "陳先生",
                "contact_phone": "0912000111",
                "items": [{"menu_item_id": it["id"], "qty": "1"}],
            },
        )
    ).json()
    oid = created["order"]["id"]
    r = await client.post(f"/online-takeout/{oid}/collect", json={"tendered": "300"})
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["points_earned"]) == Decimal("0")
    assert await _earn_rows(db_session, oid) == []


# ──────────────────────────────────────────────────────────────────────────
# LINE
# ──────────────────────────────────────────────────────────────────────────


async def test_line_receipt_pushed_for_line_member_only(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
    stub: StubLineMessenger,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant, line=True)
    await _bind(client, sess, c)
    assert stub.sent_messages == []  # binding alone sends nothing
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200
    assert len(stub.sent_messages) == 1
    sent = stub.sent_messages[0]
    assert sent["to"] == c.line_user_id
    assert "本次累積點數 10" in sent["message"].text  # type: ignore[attr-defined]

    # Member without LINE: points yes, push no.
    stub.sent_messages.clear()
    sess2 = await _open(client, seed_store, "1000")
    c2 = await _member(db_session, seed_tenant, line=False)
    await _bind(client, sess2, c2)
    co2 = await client.post(f"/tables/sessions/{sess2}/checkout", json={"tendered": "1000"})
    assert Decimal(co2.json()["points_earned"]) == Decimal("10")
    assert stub.sent_messages == []


async def test_line_failure_does_not_break_checkout(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    app.dependency_overrides[get_line_messenger] = lambda: _ExplodingMessenger()
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant, line=True)
    await _bind(client, sess, c)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200, co.text
    assert co.json()["order"]["status"] == "closed"
    assert Decimal(co.json()["points_earned"]) == Decimal("10")
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10")


# ──────────────────────────────────────────────────────────────────────────
# Referral
# ──────────────────────────────────────────────────────────────────────────


async def test_referred_member_first_in_store_spend_qualifies_referral(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    referrer = await _member(db_session, seed_tenant, name="推薦人")
    referred = await _member(db_session, seed_tenant, name="被推薦人")
    ref = Referral(
        tenant_id=seed_tenant.id,
        referrer_id=referrer.id,
        referred_id=referred.id,
        status=ReferralStatus.PENDING,
    )
    db_session.add(ref)
    await db_session.flush()

    sess = await _open(client, seed_store, "1000")
    await _bind(client, sess, referred)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    assert co.status_code == 200, co.text

    await db_session.refresh(ref)
    assert ref.status == ReferralStatus.QUALIFIED
    assert str(ref.qualifying_order_id) == co.json()["order"]["id"]
    bonus = (
        (
            await db_session.execute(
                select(CustomerPointsLedger).where(
                    CustomerPointsLedger.customer_id == referrer.id,
                    CustomerPointsLedger.reason == "referral.bonus",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(bonus) == 1


# ──────────────────────────────────────────────────────────────────────────
# Refund claw-back, CRM timeline, VIP dormancy
# ──────────────────────────────────────────────────────────────────────────


async def test_refund_of_dine_in_order_claws_points_back(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    await _bind(client, sess, c)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    oid = co.json()["order"]["id"]
    await db_session.refresh(c)
    assert c.points_balance == Decimal("10")

    r = await client.post(f"/orders/{oid}/refund", json={"reason": "客訴"})
    assert r.status_code == 200, r.text
    await db_session.refresh(c)
    assert c.points_balance == Decimal("0")
    assert await _ledger_sum(db_session, c.id) == Decimal("0")
    reasons = {
        row.reason
        for row in (
            await db_session.execute(
                select(CustomerPointsLedger).where(CustomerPointsLedger.customer_id == c.id)
            )
        )
        .scalars()
        .all()
    }
    assert reasons == {"order.earn", "refund.reverse"}


async def test_dine_in_order_appears_in_crm_timeline_with_points(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant)
    await _bind(client, sess, c)
    co = await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    order_no = co.json()["order"]["order_no"]

    tl = await client.get(f"/crm/customers/{c.id}/timeline")
    assert tl.status_code == 200, tl.text
    events = tl.json()["events"]
    types = [e["type"] for e in events]
    assert "order" in types and "points" in types
    assert any(order_no in e["title"] for e in events if e["type"] == "order")


async def test_vip_dormancy_job_sees_last_visit_from_pos_checkout(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
) -> None:
    sess = await _open(client, seed_store, "1000")
    c = await _member(db_session, seed_tenant, tier=CustomerTier.GOLD)
    await _bind(client, sess, c)

    # Before any visit: NULL last_visit_at = never visited = not a churn candidate.
    now = datetime.now(UTC) + timedelta(days=60)
    assert await run_dormant_vip_followups(db_session, now=now, tenant_id=seed_tenant.id) == 0

    await client.post(f"/tables/sessions/{sess}/checkout", json={"tendered": "1000"})
    await db_session.refresh(c)
    assert c.last_visit_at is not None

    created = await run_dormant_vip_followups(db_session, now=now, tenant_id=seed_tenant.id)
    assert created == 1
    tasks = (
        (
            await db_session.execute(
                select(CustomerTask).where(
                    CustomerTask.tenant_id == seed_tenant.id, CustomerTask.customer_id == c.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(tasks) == 1


# ──────────────────────────────────────────────────────────────────────────
# GET /customers/lookup
# ──────────────────────────────────────────────────────────────────────────


async def test_lookup_exact_match_minimal_fields_and_masked(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    c = await _member(
        db_session,
        seed_tenant,
        name="查詢者",
        phone="0912345678",
        tier=CustomerTier.SILVER,
        line=True,
    )
    c.points_balance = Decimal("42")
    await db_session.flush()

    r = await client.get("/customers/lookup", params={"phone": "0912345678"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"id", "display_name", "tier", "points_balance", "phone_masked", "has_line"}
    assert body["id"] == str(c.id)
    assert body["display_name"] == "查詢者"
    assert body["tier"] == "silver"
    assert Decimal(body["points_balance"]) == Decimal("42")
    assert body["phone_masked"] == "0912-***-678"
    assert body["has_line"] is True
    assert "0912345678" not in r.text  # full number never leaves the server


@pytest.mark.parametrize(
    "typed",
    [
        "0912-345-678",
        "0912 345 678",
        " 0912345678 ",
        "+886912345678",
        "+886 912 345 678",
        "886912345678",
        "+8860912345678",
    ],
)
async def test_lookup_normalizes_typed_phone(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant, typed: str
) -> None:
    c = await _member(db_session, seed_tenant, phone="0912345678")
    r = await client.get("/customers/lookup", params={"phone": typed})
    assert r.status_code == 200, r.text
    assert r.json()["id"] == str(c.id)


async def test_lookup_matches_stored_dashed_or_intl_format(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    dashed = await _member(db_session, seed_tenant, phone="0933-111-222")
    intl = await _member(db_session, seed_tenant, phone="+886944555666")
    r1 = await client.get("/customers/lookup", params={"phone": "0933111222"})
    r2 = await client.get("/customers/lookup", params={"phone": "0944555666"})
    assert r1.json()["id"] == str(dashed.id)
    assert r2.json()["id"] == str(intl.id)
    assert "0933111222" not in r1.text and "944555666" not in r2.text


async def test_lookup_is_exact_not_prefix_and_404s(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _member(db_session, seed_tenant, phone="0955123456")
    other = Tenant(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    db_session.add(other)
    await db_session.flush()
    await _member(db_session, other, phone="0966777888")
    await _member(db_session, seed_tenant, phone="0977888999", deleted=True)

    for phone in ("0955123", "0955123457", "0966777888", "0977888999"):
        r = await client.get("/customers/lookup", params={"phone": phone})
        assert r.status_code == 404, (phone, r.text)
        assert r.json()["error"]["code"] == "NOT_FOUND"
        assert phone not in r.text  # even the 404 body doesn't echo the number


async def test_lookup_rejects_garbage_and_missing_phone(client: httpx.AsyncClient) -> None:
    bad = await client.get("/customers/lookup", params={"phone": "abc"})
    assert bad.status_code == 422
    missing = await client.get("/customers/lookup")
    assert missing.status_code == 422
    # A missing query param, NOT "lookup" mis-parsed as a UUID path param.
    assert "customer_id" not in missing.text


async def test_lookup_route_is_registered_before_customer_id_route(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    c = await _member(db_session, seed_tenant, phone="0911222333")
    r = await client.get("/customers/lookup", params={"phone": "0911222333"})
    assert r.status_code == 200 and r.json()["id"] == str(c.id)  # not a UUID-parse 422

    paths = [getattr(rt, "path", "") for rt in customers_router.router.routes]
    assert paths.index("/customers/lookup") < paths.index("/customers/{customer_id}")

    # The real by-id route still works.
    by_id = await client.get(f"/customers/{c.id}")
    assert by_id.status_code == 200


async def test_lookup_requires_staff_login(
    anon_client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _member(db_session, seed_tenant, name="匿名查不到", phone="0922000111")
    r = await anon_client.get("/customers/lookup", params={"phone": "0922000111"})
    assert r.status_code == 401
    assert "0922" not in r.text


async def test_lookup_rejects_invalid_pos_token(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _member(db_session, seed_tenant, name="假票", phone="0922000222")
    r = await client.get(
        "/customers/lookup",
        params={"phone": "0922000222"},
        headers={"Authorization": "Bearer not.a.token"},
    )
    assert r.status_code == 401


async def test_lookup_accepts_admin_cookie(
    anon_client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _member(db_session, seed_tenant, name="店長查", phone="0922000333")
    app.dependency_overrides[get_current_tenant_id] = lambda: seed_tenant.id
    r = await anon_client.get(
        "/customers/lookup",
        params={"phone": "0922000333"},
        headers={"Cookie": f"{COOKIE_NAME}={make_session_token(get_settings())}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["display_name"] == "店長查"
