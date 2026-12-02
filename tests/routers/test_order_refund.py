"""``POST /orders/{id}/refund`` — full refund of a CLOSED order.

Money correctness is the point of these tests: every case asserts a concrete
number (drawer expected, wallet balance, points balance) rather than just a
status code. All queries are scoped to the order / customer the test created.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio  # type: ignore[import-not-found]
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from restaurant_api.api.auth import COOKIE_NAME, make_session_token
from restaurant_api.api.deps import get_current_tenant_id, get_db, get_line_messenger
from restaurant_api.api.pos_auth import PosPrincipal, make_pos_token
from restaurant_api.config import get_settings
from restaurant_api.integrations.line import StubLineMessenger
from restaurant_api.main import app
from restaurant_api.models import (
    AuditLog,
    Customer,
    CustomerPointsLedger,
    CustomerStoredValueLedger,
    CustomerTier,
    Employee,
    EmployeeRole,
    MenuItem,
    Order,
    StockMovement,
    Store,
    Tenant,
)
from restaurant_api.schemas.stored_value import StoredValueSpendRequest, StoredValueTopUpRequest
from restaurant_api.services import stored_value_service
from restaurant_api.services.pin_security import hash_pin

pytestmark = pytest.mark.asyncio

_MANAGER_PIN = "246810"
_STAFF_PIN = "135790"


# ──────────────────────────────────────────────────────────────────────────
# Fixtures / helpers
# ──────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, seed_tenant: Tenant
) -> AsyncIterator[httpx.AsyncClient]:
    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_tenant_id] = lambda: seed_tenant.id
    stub = StubLineMessenger()
    app.dependency_overrides[get_line_messenger] = lambda: stub
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _emp(
    db: AsyncSession, tenant: Tenant, store: Store, *, role: EmployeeRole, pin: str
) -> Employee:
    e = Employee(
        tenant_id=tenant.id,
        store_id=store.id,
        full_name=f"{role.value}-{uuid.uuid4().hex[:4]}",
        role=role,
        hourly_wage=Decimal("183"),
        hired_on=date(2026, 1, 1),
        is_active=True,
        pin_hash=hash_pin(pin),
    )
    db.add(e)
    await db.flush()
    return e


@pytest_asyncio.fixture
async def manager(db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store) -> Employee:
    return await _emp(db_session, seed_tenant, seed_store, role=EmployeeRole.MANAGER, pin=_MANAGER_PIN)


@pytest_asyncio.fixture
async def staff(db_session: AsyncSession, seed_tenant: Tenant, seed_store: Store) -> Employee:
    return await _emp(db_session, seed_tenant, seed_store, role=EmployeeRole.STAFF, pin=_STAFF_PIN)


@pytest_asyncio.fixture
async def customer(db_session: AsyncSession, seed_tenant: Tenant) -> Customer:
    c = Customer(
        tenant_id=seed_tenant.id,
        display_name="退款測試",
        phone=f"0911{uuid.uuid4().hex[:6]}",
        tier=CustomerTier.REGULAR,
    )
    db_session.add(c)
    await db_session.flush()
    return c


def _admin() -> dict[str, str]:
    """Admin (店長後台) session cookie — for the setup/inspection calls.

    ``/orders`` now requires a login and this module keeps the REAL ``require_staff``
    live (the refund tests are about *who* is authorized), so setup calls pass the
    admin cookie per request rather than via a client-wide override.
    """
    return {"Cookie": f"{COOKIE_NAME}={make_session_token(get_settings())}"}


def _bearer(emp: Employee) -> dict[str, str]:
    assert emp.store_id is not None
    token = make_pos_token(
        PosPrincipal(employee_id=emp.id, store_id=emp.store_id, role=emp.role), get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


async def _create_order(
    client: httpx.AsyncClient,
    store: Store,
    item: MenuItem,
    *,
    total: str,
    payments: list[tuple[str, str]],
    customer_id: uuid.UUID | None = None,
    invoice_number: str | None = None,
) -> str:
    body: dict[str, Any] = {
        "store_id": str(store.id),
        "order_no": f"R-{uuid.uuid4().hex[:8]}",
        "business_date": date.today().isoformat(),
        "opened_at": datetime.now(UTC).isoformat(),
        "lines": [{"menu_item_id": str(item.id), "qty": "1", "unit_price": total}],
        "payments": [{"method": m, "amount": a} for m, a in payments],
    }
    if customer_id is not None:
        body["customer_id"] = str(customer_id)
    if invoice_number is not None:
        body["invoice_number"] = invoice_number
    r = await client.post("/orders", json=body, headers=_admin())
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _close(client: httpx.AsyncClient, order_id: str) -> None:
    r = await client.post(f"/orders/{order_id}/close", json={}, headers=_admin())
    assert r.status_code == 200, r.text


async def _closed_order(client: httpx.AsyncClient, store: Store, item: MenuItem, **kw: Any) -> str:
    oid = await _create_order(client, store, item, **kw)
    await _close(client, oid)
    return oid


async def _refund(
    client: httpx.AsyncClient,
    order_id: str,
    *,
    auth: Employee | None = None,
    override: dict[str, str] | None = None,
    reason: str | None = "客訴:餐點有異物",
) -> httpx.Response:
    body: dict[str, Any] = {}
    if reason is not None:
        body["reason"] = reason
    if override is not None:
        body["override"] = override
    headers = _bearer(auth) if auth is not None else {}
    return await client.post(f"/orders/{order_id}/refund", json=body, headers=headers)


async def _open_drawer(client: httpx.AsyncClient, store: Store, emp: Employee, float_: str) -> str:
    r = await client.post(
        "/cash-drawer/open",
        json={"store_id": str(store.id), "opened_by": str(emp.id), "opening_float": float_},
        headers=_admin(),
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _expected(client: httpx.AsyncClient, drawer_id: str) -> dict[str, Any]:
    r = await client.get(f"/cash-drawer/{drawer_id}/expected", headers=_admin())
    assert r.status_code == 200, r.text
    return r.json()


async def _sv_ledger_sum(db: AsyncSession, customer_id: uuid.UUID) -> Decimal:
    return (
        await db.execute(
            select(func.coalesce(func.sum(CustomerStoredValueLedger.delta), 0)).where(
                CustomerStoredValueLedger.customer_id == customer_id
            )
        )
    ).scalar_one()


async def _points_ledger_sum(db: AsyncSession, customer_id: uuid.UUID) -> Decimal:
    return (
        await db.execute(
            select(func.coalesce(func.sum(CustomerPointsLedger.delta), 0)).where(
                CustomerPointsLedger.customer_id == customer_id
            )
        )
    ).scalar_one()


# ──────────────────────────────────────────────────────────────────────────
# Cash + state transition
# ──────────────────────────────────────────────────────────────────────────


async def test_cash_refund_transitions_closed_to_refunded(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=manager)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["order"]["status"] == "refunded"
    assert Decimal(body["refund_total"]) == Decimal("300")
    assert Decimal(body["cash_refunded"]) == Decimal("300")
    assert Decimal(body["stored_value_refunded"]) == Decimal("0")


async def test_refund_persists_refunded_at_and_reason_in_taipei(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    body = (await _refund(client, oid, auth=manager, reason="客人臨時取消")).json()

    assert body["refunded_at"].endswith("+08:00")
    assert body["order"]["refunded_at"].endswith("+08:00")
    assert body["order"]["refund_reason"] == "客人臨時取消"
    row = await db_session.get(Order, uuid.UUID(oid))
    assert row is not None
    assert row.refunded_at is not None
    assert row.refund_reason == "客人臨時取消"


async def test_refund_writes_negative_same_method_mirror_payment(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    body = (await _refund(client, oid, auth=manager)).json()

    pays = body["order"]["payments"]
    original = next(p for p in pays if Decimal(p["amount"]) > 0)
    reversal = next(p for p in pays if Decimal(p["amount"]) < 0)
    assert reversal["method"] == "cash"
    assert Decimal(reversal["amount"]) == Decimal("-300")
    assert reversal["reference"] == f"refund:{original['id']}"
    assert sum(Decimal(p["amount"]) for p in pays) == Decimal("0")


async def test_cash_refund_reduces_drawer_expected_exactly_once(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    drawer = await _open_drawer(client, seed_store, manager, "1000")
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])
    before = await _expected(client, drawer)
    assert Decimal(before["expected_close"]) == Decimal("1300")

    assert (await _refund(client, oid, auth=manager)).status_code == 200
    after = await _expected(client, drawer)

    # Sale stays a sale; refund is its own bucket; expected drops by exactly 300.
    assert Decimal(after["cash_sales"]) == Decimal("300")
    assert Decimal(after["cash_refunds"]) == Decimal("300")
    assert Decimal(after["expected_close"]) == Decimal("1000")
    assert Decimal(before["expected_close"]) - Decimal(after["expected_close"]) == Decimal("300")
    assert after["order_count"] == 1


async def test_credit_card_refund_flags_gateway_and_leaves_drawer(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    drawer = await _open_drawer(client, seed_store, manager, "500")
    oid = await _closed_order(client, seed_store, seed_menu_item, total="800", payments=[("credit", "800")])

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["cash_refunded"]) == Decimal("0")
    [rev] = body["payment_reversals"]
    assert rev["method"] == "credit"
    assert Decimal(rev["amount"]) == Decimal("-800")
    assert rev["gateway_action_required"] is True
    assert Decimal((await _expected(client, drawer))["expected_close"]) == Decimal("500")


# ──────────────────────────────────────────────────────────────────────────
# 儲值 + mixed tender
# ──────────────────────────────────────────────────────────────────────────


async def _pay_with_stored_value(
    db: AsyncSession, tenant: Tenant, customer: Customer, order_id: str, amount: str
) -> None:
    await stored_value_service.spend(
        db,
        customer.id,
        StoredValueSpendRequest(amount=Decimal(amount), source_order_id=uuid.UUID(order_id)),
        tenant_id=tenant.id,
    )


async def test_stored_value_refund_credits_wallet_and_balance_matches_ledger(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    customer: Customer,
) -> None:
    await stored_value_service.top_up(
        db_session, customer.id, StoredValueTopUpRequest(amount=Decimal("1000")), tenant_id=seed_tenant.id
    )  # 1000 + 200 bonus = 1200
    oid = await _create_order(client, seed_store, seed_menu_item, total="400", payments=[("voucher", "400")])
    await _pay_with_stored_value(db_session, seed_tenant, customer, oid, "400")
    await _close(client, oid)
    await db_session.refresh(customer)
    assert customer.stored_value_balance == Decimal("800")

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["stored_value_refunded"]) == Decimal("400")
    await db_session.refresh(customer)
    assert customer.stored_value_balance == Decimal("1200")
    assert await _sv_ledger_sum(db_session, customer.id) == customer.stored_value_balance
    refund_rows = (
        await db_session.execute(
            select(CustomerStoredValueLedger).where(
                CustomerStoredValueLedger.customer_id == customer.id,
                CustomerStoredValueLedger.reason == "refund",
            )
        )
    ).scalars().all()
    assert [(r.delta, r.source_order_id) for r in refund_rows] == [(Decimal("400"), uuid.UUID(oid))]


async def test_mixed_cash_and_stored_value_refund_routes_each_leg(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    customer: Customer,
) -> None:
    await stored_value_service.top_up(
        db_session, customer.id, StoredValueTopUpRequest(amount=Decimal("300")), tenant_id=seed_tenant.id
    )  # under 500 → no bonus
    drawer = await _open_drawer(client, seed_store, manager, "1000")
    oid = await _create_order(
        client, seed_store, seed_menu_item, total="500", payments=[("cash", "200"), ("voucher", "300")]
    )
    await _pay_with_stored_value(db_session, seed_tenant, customer, oid, "300")
    await _close(client, oid)
    assert Decimal((await _expected(client, drawer))["expected_close"]) == Decimal("1200")

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["refund_total"]) == Decimal("500")
    assert Decimal(body["cash_refunded"]) == Decimal("200")
    assert Decimal(body["stored_value_refunded"]) == Decimal("300")
    # Only the cash leg leaves the till.
    assert Decimal((await _expected(client, drawer))["expected_close"]) == Decimal("1000")
    await db_session.refresh(customer)
    assert customer.stored_value_balance == Decimal("300")
    assert await _sv_ledger_sum(db_session, customer.id) == Decimal("300")


# ──────────────────────────────────────────────────────────────────────────
# Points
# ──────────────────────────────────────────────────────────────────────────


async def test_refund_reverses_earned_points_and_balance_matches_ledger(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    customer: Customer,
) -> None:
    oid = await _closed_order(
        client, seed_store, seed_menu_item, total="1000", payments=[("cash", "1000")],
        customer_id=customer.id,
    )
    await db_session.refresh(customer)
    assert customer.points_balance == Decimal("10")  # 1 pt / 100 TWD, regular tier

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["points_reversed"]) == Decimal("10")
    rev = (
        await db_session.execute(
            select(CustomerPointsLedger).where(
                CustomerPointsLedger.source_order_id == uuid.UUID(oid),
                CustomerPointsLedger.reason == "refund.reverse",
            )
        )
    ).scalars().all()
    assert [r.delta for r in rev] == [Decimal("-10")]
    await db_session.refresh(customer)
    assert customer.points_balance == Decimal("0")
    assert await _points_ledger_sum(db_session, customer.id) == customer.points_balance


def _expiry_runs_far_in_future(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the nightly expiry job believe it is 10 years later.

    The points ledger is append-only (DB RULE blocks UPDATE), so we can't move
    an earn row's ``expires_at`` into the past — instead we move the job's clock.
    """
    import restaurant_api.jobs.points_expire as points_expire

    future = datetime.now(UTC).replace(year=datetime.now(UTC).year + 10)

    class _FutureDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return future

    monkeypatch.setattr(points_expire, "datetime", _FutureDatetime)


async def test_points_expiry_after_refund_does_not_deduct_twice(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    customer: Customer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refund first, then the earned points' expiry date passes."""
    from restaurant_api.jobs.points_expire import run_points_expire

    oid = await _closed_order(
        client, seed_store, seed_menu_item, total="1000", payments=[("cash", "1000")],
        customer_id=customer.id,
    )
    await _refund(client, oid, auth=manager)

    _expiry_runs_far_in_future(monkeypatch)
    await run_points_expire(session=db_session)

    expired = (
        await db_session.execute(
            select(CustomerPointsLedger).where(
                CustomerPointsLedger.source_order_id == uuid.UUID(oid),
                CustomerPointsLedger.reason == "expire.batch",
            )
        )
    ).scalars().all()
    assert expired == []  # the refund already took these points back
    await db_session.refresh(customer)
    assert customer.points_balance == Decimal("0")
    assert await _points_ledger_sum(db_session, customer.id) == Decimal("0")


async def test_refund_after_points_expired_does_not_deduct_twice(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    customer: Customer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The earned points expire first, then the order is refunded."""
    from restaurant_api.jobs.points_expire import run_points_expire

    oid = await _closed_order(
        client, seed_store, seed_menu_item, total="1000", payments=[("cash", "1000")],
        customer_id=customer.id,
    )
    _expiry_runs_far_in_future(monkeypatch)
    await run_points_expire(session=db_session)
    await db_session.refresh(customer)
    assert customer.points_balance == Decimal("0")

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["points_reversed"]) == Decimal("0")
    reversed_rows = (
        await db_session.execute(
            select(CustomerPointsLedger).where(
                CustomerPointsLedger.source_order_id == uuid.UUID(oid),
                CustomerPointsLedger.reason == "refund.reverse",
            )
        )
    ).scalars().all()
    assert reversed_rows == []
    await db_session.refresh(customer)
    assert customer.points_balance == Decimal("0")
    assert await _points_ledger_sum(db_session, customer.id) == Decimal("0")


async def test_refund_without_points_writes_no_reversal_row(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    body = (await _refund(client, oid, auth=manager)).json()

    assert Decimal(body["points_reversed"]) == Decimal("0")
    n = (
        await db_session.execute(
            select(func.count()).select_from(CustomerPointsLedger).where(
                CustomerPointsLedger.source_order_id == uuid.UUID(oid)
            )
        )
    ).scalar_one()
    assert n == 0


# ──────────────────────────────────────────────────────────────────────────
# State guards
# ──────────────────────────────────────────────────────────────────────────


async def test_refund_open_order_is_409(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _create_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=manager)

    assert r.status_code == 409
    assert r.json()["error"]["details"]["current_status"] == "open"


async def test_refund_voided_order_is_409(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])
    assert (await client.post(f"/orders/{oid}/void", json={"reason": "打錯單"}, headers=_admin())).status_code == 200

    r = await _refund(client, oid, auth=manager)

    assert r.status_code == 409
    assert r.json()["error"]["details"]["current_status"] == "voided"


async def test_double_refund_is_409_and_moves_no_more_money(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])
    assert (await _refund(client, oid, auth=manager)).status_code == 200

    r = await _refund(client, oid, auth=manager)

    assert r.status_code == 409
    assert r.json()["error"]["details"]["current_status"] == "refunded"
    order = (await client.get(f"/orders/{oid}", headers=_admin())).json()
    assert len(order["payments"]) == 2  # original + one reversal, not two


async def test_void_after_refund_is_409(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])
    assert (await _refund(client, oid, auth=manager)).status_code == 200

    r = await client.post(f"/orders/{oid}/void", json={"reason": "再作廢"}, headers=_admin())

    assert r.status_code == 409
    assert (await client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "refunded"


@pytest.mark.parametrize("reason", [None, ""])
async def test_refund_requires_reason_422(
    client: httpx.AsyncClient,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
    reason: str | None,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=manager, reason=reason)

    assert r.status_code == 422


# ──────────────────────────────────────────────────────────────────────────
# Authorization + audit
# ──────────────────────────────────────────────────────────────────────────


async def test_refund_without_any_login_is_401_and_order_unchanged(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid)

    assert r.status_code == 401  # no cookie, no POS token: rejected at the login gate
    assert (await client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "closed"


async def test_staff_token_without_override_is_403(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, staff: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=staff)

    assert r.status_code == 403


async def test_wrong_override_pin_is_403(
    client: httpx.AsyncClient,
    seed_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=staff, override={"employee_id": str(manager.id), "pin": "000000"})

    assert r.status_code == 403
    assert (await client.get(f"/orders/{oid}", headers=_admin())).json()["status"] == "closed"


async def test_manager_override_audits_manager_as_actor(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    staff: Employee,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(
        client, oid, auth=staff, override={"employee_id": str(manager.id), "pin": _MANAGER_PIN}
    )

    assert r.status_code == 200, r.text
    assert r.json()["authorized_by"] == str(manager.id)
    assert r.json()["authorized_via"] == "override"
    [row] = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == uuid.UUID(oid), AuditLog.action == "order.refunded"
            )
        )
    ).scalars().all()
    assert row.actor_id == manager.id
    assert row.reason == "客訴:餐點有異物"
    assert row.after is not None and row.after["authorized_via"] == "override"
    assert row.after["refund_total"] == "300.0000"


async def test_manager_token_self_authorizes_and_audits_self(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    r = await _refund(client, oid, auth=manager)

    assert r.json()["authorized_via"] == "self"
    actor = (
        await db_session.execute(
            select(AuditLog.actor_id).where(
                AuditLog.target_id == uuid.UUID(oid), AuditLog.action == "order.refunded"
            )
        )
    ).scalar_one()
    assert actor == manager.id


# ──────────────────────────────────────────────────────────────────────────
# Invoice + stock
# ──────────────────────────────────────────────────────────────────────────


async def test_issued_invoice_flags_manual_allowance_in_response_and_audit(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    manager: Employee,
) -> None:
    oid = await _closed_order(
        client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")],
        invoice_number="AB12345678",
    )

    body = (await _refund(client, oid, auth=manager)).json()

    assert body["invoice_action_required"] is True
    assert body["invoice_number"] == "AB12345678"
    assert "折讓" in body["invoice_note"]
    after = (
        await db_session.execute(
            select(AuditLog.after).where(
                AuditLog.target_id == uuid.UUID(oid), AuditLog.action == "order.refunded"
            )
        )
    ).scalar_one()
    assert after["invoice_action_required"] is True


async def test_no_invoice_means_no_manual_flag(
    client: httpx.AsyncClient, seed_store: Store, seed_menu_item: MenuItem, manager: Employee
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])

    body = (await _refund(client, oid, auth=manager)).json()

    assert body["invoice_action_required"] is False
    assert body["invoice_note"] is None


async def test_refund_does_not_restore_stock(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_store: Store,
    seed_menu_item: MenuItem,
    seed_recipe: Any,
    manager: Employee,
) -> None:
    oid = await _closed_order(client, seed_store, seed_menu_item, total="300", payments=[("cash", "300")])
    line_ids = [uuid.UUID(ln["id"]) for ln in (await client.get(f"/orders/{oid}", headers=_admin())).json()["lines"]]

    def _count_stmt() -> Any:
        return select(func.count()).select_from(StockMovement).where(
            StockMovement.store_id == seed_store.id,
            or_(
                StockMovement.source_id.in_(line_ids),
                StockMovement.source_id == uuid.UUID(oid),
            ),
        )

    before = (await db_session.execute(_count_stmt())).scalar_one()
    assert before == 1  # the sale consumption row

    assert (await _refund(client, oid, auth=manager)).status_code == 200

    assert (await db_session.execute(_count_stmt())).scalar_one() == before
