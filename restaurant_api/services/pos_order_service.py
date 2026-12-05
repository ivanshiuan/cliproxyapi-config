"""POS session ordering + cash checkout (P1.3b / P1.4).

Builds on the table-session flow: each seated party has exactly one *open*
order bound to its ``table_session_id``. This service owns the per-line POS
operations (add / change qty / 退菜) and the cash settlement that closes both
the order and the seating.

Design choices:
- Reuses ``orders_service`` internals (``_add_line_with_movement``,
  ``order_to_response``, ``_load_order_with_relations``, ``_compute_net_revenue``)
  so the BOM auto-deduct + KDS routing + response shaping stay identical to
  the ingest path — no divergence, no duplicated ledger logic.
- Unit price is snapshotted from the menu item server-side; the POS never
  sends a price (prevents till-side price tampering).
- 退菜 deletes the line and writes reversing stock movements (append-only
  ledger stays intact) plus an audit row — the removal is fully reconstructable.
- Cash checkout records an ``order_payments`` row, closes the order, and
  closes the table session in one transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.errors import ConflictError, NotFoundError, ValidationError
from ..api.pos_auth import PosPrincipal
from ..integrations.line import LineMessenger
from ..models import (
    ComboComponent,
    Customer,
    CustomerPointsLedger,
    DiscountKind,
    Ingredient,
    MenuItem,
    ModifierGroup,
    ModifierOption,
    MovementType,
    Order,
    OrderChannel,
    OrderDiscount,
    OrderLine,
    OrderLineModifier,
    OrderPayment,
    OrderStatus,
    OrderType,
    PaymentMethod,
    StockMovement,
    TableSession,
    TableSessionStatus,
)
from ..models.base import uuid7
from ..schemas.orders import OrderCustomer, OrderLineCreate, OrderResponse
from ..schemas.pos_orders import (
    CheckoutCashRequest,
    CheckoutQuote,
    CheckoutResult,
    CollectOnlineTakeoutRequest,
    DiscountApplyRequest,
    InvoiceInfoFields,
    LineAddRequest,
    LineUpdateRequest,
    LineVoidRequest,
    OnlineTakeoutRequest,
    OnlineTakeoutResult,
    PartialPayRequest,
    PartialPayResult,
    PickupBoardEntry,
    ServiceChargeRequest,
    TakeoutSaleRequest,
)
from ..schemas.tables import TableSessionMerge
from . import (
    discount_rule_service,
    menu_service,
    orders_service,
    pos_auth_service,
    referral_service,
)
from .audit_service import audit
from .customers_service import mask_phone
from .event_hub import record_event
from .permissions import SensitiveAction

_TPE = ZoneInfo("Asia/Taipei")


# ──────────────────────────────────────────────────────────────────────────
# Session → order binding
# ──────────────────────────────────────────────────────────────────────────


async def _load_open_session(
    session: AsyncSession, session_id: uuid.UUID, tenant_id: uuid.UUID
) -> TableSession:
    row = (
        await session.execute(
            select(TableSession).where(
                TableSession.id == session_id,
                TableSession.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(
            message=f"table session {session_id} not found",
            details={"session_id": str(session_id)},
        )
    if row.status != TableSessionStatus.OPEN:
        raise ConflictError(
            message=f"table session is {row.status.value}, not open",
            details={"current": row.status.value},
        )
    return row


async def _get_or_create_session_order(
    session: AsyncSession,
    ts: TableSession,
    *,
    tenant_id: uuid.UUID,
    channel: OrderChannel = OrderChannel.POS,
) -> Order:
    """Return the open order bound to this session, creating one if absent.

    ``channel`` marks who *opened* the order (POS clerk vs table-QR customer);
    a session only ever has one open order, so later adds from the other side
    join the same bill.

    Concurrency: two first-touch requests (POS fetching order+quote in
    parallel, or a clerk racing a table-QR phone) can both see "no order yet"
    in their own transactions. The ``uq_orders_one_open_per_session`` partial
    unique index makes the loser's INSERT fail; we catch that inside a
    SAVEPOINT and adopt the winner's row instead of surfacing a 500.
    """

    async def _existing() -> Order | None:
        return (
            await session.execute(
                select(Order).where(
                    Order.table_session_id == ts.id,
                    Order.status == OrderStatus.OPEN,
                    Order.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    existing = await _existing()
    if existing is not None:
        return existing

    business_date = datetime.now(_TPE).date()
    order = Order(
        tenant_id=tenant_id,
        store_id=ts.store_id,
        order_no=f"POS-{ts.id.hex[:12]}",
        business_date=business_date,
        status=OrderStatus.OPEN,
        order_type=OrderType.DINE_IN,
        channel=channel,
        table_session_id=ts.id,
    )
    try:
        async with session.begin_nested():
            session.add(order)
            await session.flush()
    except IntegrityError:
        # Lost the race — the SAVEPOINT rolled back only our INSERT (and
        # expunged ``order``); the winner's committed row is now visible
        # (our INSERT blocked on the index until the winner committed).
        winner = await _existing()
        if winner is None:  # pragma: no cover — only if winner also rolled back
            raise
        return winner
    return order


# ──────────────────────────────────────────────────────────────────────────
# Member (會員) helpers — bind / brief / settle loyalty
# ──────────────────────────────────────────────────────────────────────────


async def _load_member(
    session: AsyncSession, customer_id: uuid.UUID, tenant_id: uuid.UUID
) -> Customer:
    """Same-tenant, not soft-deleted member or 404 (never leak other tenants)."""
    row = (
        await session.execute(
            select(Customer).where(
                Customer.id == customer_id,
                Customer.tenant_id == tenant_id,
                Customer.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(
            message=f"customer {customer_id} not found",
            details={"customer_id": str(customer_id)},
        )
    return row


async def _customer_brief(session: AsyncSession, order: Order) -> OrderCustomer | None:
    """Masked member card for the bill (None when no member is bound)."""
    if order.customer_id is None:
        return None
    c = (
        await session.execute(
            select(Customer).where(
                Customer.id == order.customer_id,
                Customer.tenant_id == order.tenant_id,
            )
        )
    ).scalar_one_or_none()
    if c is None:
        return None
    return OrderCustomer(
        id=c.id,
        display_name=c.display_name,
        tier=c.tier.value,
        points_balance=c.points_balance,
        phone_masked=mask_phone(c.phone),
    )


async def _respond(session: AsyncSession, order: Order) -> OrderResponse:
    """``order_to_response`` plus the masked ``customer`` card."""
    resp = orders_service.order_to_response(order)
    brief = await _customer_brief(session, order)
    if brief is None:
        return resp
    return resp.model_copy(update={"customer": brief})


async def _settle_member_loyalty(
    session: AsyncSession,
    order: Order,
    *,
    closed_dt: datetime,
    messenger: LineMessenger | None,
) -> Decimal:
    """Credit a bound member for a just-settled POS order. Returns points earned.

    MUST be called AFTER ``order.status = CLOSED`` has been flushed (the visit
    streak counts this order as a CLOSED visit). No-op without a member.

    Idempotent: if an ``order.earn`` ledger row with ``source_order_id =
    order.id`` already exists the whole step is skipped (a retry / double tap
    can never double-credit points, lifetime value, or the referral bonus) and
    the previously earned amount is returned. Reuses the shared accrual used by
    ``POST /orders/{id}/close`` — no duplicated points math. 服務費 is never
    part of the base (``compute_net_revenue`` is discount-stacked line total).
    """
    if order.customer_id is None:
        return Decimal("0")

    already = (
        await session.execute(
            select(CustomerPointsLedger.delta).where(
                CustomerPointsLedger.tenant_id == order.tenant_id,
                CustomerPointsLedger.reason == "order.earn",
                CustomerPointsLedger.source_order_id == order.id,
            )
        )
    ).scalars().all()
    if already:
        return sum(already, Decimal("0"))

    net = orders_service.compute_net_revenue(order)
    points = await orders_service.accrue_points_and_notify(
        session,
        order=order,
        net_revenue=net,
        closed_dt=closed_dt,
        messenger=messenger,
    )
    # 裂變: referred buyer's first closed order qualifies the referral
    # (itself idempotent).
    await referral_service.qualify_referral(
        session,
        referred_id=order.customer_id,
        tenant_id=order.tenant_id,
        order_id=order.id,
        messenger=messenger,
    )
    return points


# ──────────────────────────────────────────────────────────────────────────
# Public operations
# ──────────────────────────────────────────────────────────────────────────


async def get_session_order(
    session: AsyncSession, session_id: uuid.UUID, *, tenant_id: uuid.UUID
) -> OrderResponse:
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return await _respond(session, order)


async def bind_customer(
    session: AsyncSession,
    session_id: uuid.UUID,
    customer_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
) -> OrderResponse:
    """綁定 / 換綁會員到此桌次的 OPEN 訂單 (沒訂單就先建).

    Only an OPEN order can change member: a closed/paid session 409s (points
    were already credited to whoever was bound at checkout — swapping then
    would mis-attribute the earn and break refund claw-back). Member must be
    same-tenant and not soft-deleted (else 404). Never touches amounts, so the
    已收款 guard is not involved.
    """
    ts = await _load_open_session(session, session_id, tenant_id)
    member = await _load_member(session, customer_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _guard_order_open(order)
    before = order.customer_id
    if before != member.id:
        order.customer_id = member.id
        await session.flush()
        await audit(
            session,
            action="pos.order.customer_bound",
            tenant_id=tenant_id,
            store_id=order.store_id,
            actor_id=actor_id,
            target=("orders", order.id),
            before={"customer_id": str(before) if before else None},
            after={"customer_id": str(member.id)},
        )
        await record_event(
            session,
            tenant_id=tenant_id,
            store_id=order.store_id,
            event_type="order.customer_bound",
            table_id=ts.table_id,
            session_id=ts.id,
            payload={"order_id": str(order.id)},
        )
    return await _respond(session, order)


async def unbind_customer(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
) -> OrderResponse:
    """解除綁定 (OPEN 訂單才可; 沒綁定時為 no-op)."""
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _guard_order_open(order)
    before = order.customer_id
    if before is not None:
        order.customer_id = None
        await session.flush()
        await audit(
            session,
            action="pos.order.customer_unbound",
            tenant_id=tenant_id,
            store_id=order.store_id,
            actor_id=actor_id,
            target=("orders", order.id),
            before={"customer_id": str(before)},
            after={"customer_id": None},
        )
        await record_event(
            session,
            tenant_id=tenant_id,
            store_id=order.store_id,
            event_type="order.customer_unbound",
            table_id=ts.table_id,
            session_id=ts.id,
            payload={"order_id": str(order.id)},
        )
    return await _respond(session, order)


async def add_line(
    session: AsyncSession,
    session_id: uuid.UUID,
    payload: LineAddRequest,
    *,
    tenant_id: uuid.UUID,
    channel: OrderChannel = OrderChannel.POS,
) -> OrderResponse:
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(
        session, ts, tenant_id=tenant_id, channel=channel
    )

    item = (
        await session.execute(
            select(MenuItem).where(
                MenuItem.id == payload.menu_item_id,
                MenuItem.tenant_id == tenant_id,
                MenuItem.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise NotFoundError(
            message=f"menu item {payload.menu_item_id} not found",
            details={"menu_item_id": str(payload.menu_item_id)},
        )
    _guard_available_now(item)

    unit_price, selected_options = await _resolve_modifiers(
        session, item, payload.modifier_option_ids, tenant_id=tenant_id
    )
    line_payload = OrderLineCreate(
        menu_item_id=payload.menu_item_id,
        qty=payload.qty,
        unit_price=unit_price,
        notes=payload.notes,
        # POS/table-QR lines default onto the KDS board; an explicit request
        # station wins, then the item's 廚房自動分站 default, then "kitchen".
        kitchen_station=payload.kitchen_station or _resolve_kitchen_station(item),
    )
    now = datetime.now(UTC)
    placeholder: dict[str, Ingredient] = {}

    async def _get_placeholder() -> Ingredient:
        if "ing" not in placeholder:
            placeholder["ing"] = await orders_service._placeholder_ingredient(
                session, tenant_id, ts.store_id
            )
        return placeholder["ing"]

    line = await orders_service._add_line_with_movement(
        session=session,
        order=order,
        tenant_id=tenant_id,
        store_id=ts.store_id,
        line_payload=line_payload,
        get_placeholder=_get_placeholder,
        occurred_at=now,
    )
    for opt in selected_options:
        session.add(
            OrderLineModifier(
                tenant_id=tenant_id,
                order_line_id=line.id,
                modifier_option_id=opt.id,
                option_name=opt.name,
                price_delta=opt.price_delta,
            )
        )
    await _expand_combo(
        session,
        order=order,
        parent_line=line,
        combo_item_id=item.id,
        tenant_id=tenant_id,
        store_id=ts.store_id,
        get_placeholder=_get_placeholder,
        occurred_at=now,
    )
    await audit(
        session,
        action="pos_order.line_added",
        tenant_id=tenant_id,
        store_id=ts.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        after={
            "menu_item_id": str(payload.menu_item_id),
            "qty": str(payload.qty),
            "unit_price": str(unit_price),
            "modifier_option_ids": [str(o.id) for o in selected_options],
        },
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=ts.store_id,
        event_type="order.line_added",
        table_id=ts.table_id,
        session_id=ts.id,
        payload={"order_id": str(order.id), "menu_item_id": str(payload.menu_item_id)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return await _respond(session, order)


# ──────────────────────────────────────────────────────────────────────────
# 口味選項組/加價購 + 套餐組合 + 廚房自動分站
# ──────────────────────────────────────────────────────────────────────────


_STATION_LITERALS: dict[str, Literal["kitchen", "bar", "dessert", "counter"]] = {
    "kitchen": "kitchen",
    "bar": "bar",
    "dessert": "dessert",
    "counter": "counter",
}


def _apply_invoice_info(order: Order, payload: InvoiceInfoFields) -> None:
    """發票資訊登錄 (🟡): stash 統編/載具 onto the order at checkout time.

    Not a real 統一發票 issuance (no MoF API yet) — just records what the
    customer asked for so the invoice module can pick it up later.
    """
    if payload.buyer_tax_id is not None:
        order.buyer_tax_id = payload.buyer_tax_id
    if payload.carrier_type is not None:
        order.carrier_type = payload.carrier_type
        order.carrier_id = payload.carrier_id


def _guard_available_now(item: MenuItem) -> None:
    """時段菜單: reject adding a line for an item outside its configured
    availability window (e.g. ordering 宵夜-only items at lunch)."""
    if not menu_service.is_item_available_now(item):
        raise ConflictError(
            message=f"「{item.name}」目前不在供應時段"
            f" ({item.available_start_time} - {item.available_end_time})",
            details={
                "menu_item_id": str(item.id),
                "available_start_time": str(item.available_start_time),
                "available_end_time": str(item.available_end_time),
            },
        )


def _resolve_kitchen_station(item: MenuItem) -> Literal["kitchen", "bar", "dessert", "counter"]:
    """廚房自動分站: item's configured default, falling back to "kitchen"."""
    if item.default_kitchen_station is None:
        return "kitchen"
    return _STATION_LITERALS[item.default_kitchen_station.value]


async def _resolve_modifiers(
    session: AsyncSession,
    item: MenuItem,
    option_ids: list[uuid.UUID],
    *,
    tenant_id: uuid.UUID,
) -> tuple[Decimal, list[ModifierOption]]:
    """Validate the selected modifier options against the item's groups and
    return ``(unit_price_with_deltas, selected_options)``.

    Every configured group's cardinality (``min_select``..``max_select``) is
    enforced regardless of what the caller sent — an item with a required
    甜度 group can't be ordered with zero sugar choices.
    """
    groups = (
        await session.execute(
            select(ModifierGroup).where(
                ModifierGroup.menu_item_id == item.id,
                ModifierGroup.tenant_id == tenant_id,
                ModifierGroup.deleted_at.is_(None),
                ModifierGroup.is_active.is_(True),
            )
        )
    ).scalars().all()
    if not groups and not option_ids:
        return item.price, []

    options: list[ModifierOption] = []
    if option_ids:
        options = list(
            (
                await session.execute(
                    select(ModifierOption).where(
                        ModifierOption.id.in_(option_ids),
                        ModifierOption.tenant_id == tenant_id,
                        ModifierOption.deleted_at.is_(None),
                        ModifierOption.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(options) != len(set(option_ids)):
            raise NotFoundError(
                message="modifier option not found",
                details={"modifier_option_ids": [str(i) for i in option_ids]},
            )

    group_by_id = {g.id: g for g in groups}
    selected_by_group: dict[uuid.UUID, list[ModifierOption]] = {}
    for opt in options:
        if opt.group_id not in group_by_id:
            raise ValidationError(f"選項「{opt.name}」不屬於此品項")
        selected_by_group.setdefault(opt.group_id, []).append(opt)
    for g in groups:
        chosen = len(selected_by_group.get(g.id, []))
        if not (g.min_select <= chosen <= g.max_select):
            raise ValidationError(
                f"「{g.name}」需選擇 {g.min_select}-{g.max_select} 項, 目前選了 {chosen} 項"
            )

    price_delta_total = sum((o.price_delta for o in options), Decimal("0"))
    return item.price + price_delta_total, options


async def _expand_combo(
    session: AsyncSession,
    *,
    order: Order,
    parent_line: OrderLine,
    combo_item_id: uuid.UUID,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
    get_placeholder,
    occurred_at: datetime,
) -> None:
    """套餐組合: auto-expand a combo item's line into zero-price component
    tickets so the kitchen still gets one card per component, routed to that
    component's own station. The combo's own price already covers everyone —
    components are $0 lines that exist purely for prep visibility."""
    components = (
        await session.execute(
            select(ComboComponent)
            .where(
                ComboComponent.combo_item_id == combo_item_id,
                ComboComponent.tenant_id == tenant_id,
            )
            .order_by(ComboComponent.sort_order)
        )
    ).scalars().all()
    if not components:
        return

    component_items = {
        m.id: m
        for m in (
            await session.execute(
                select(MenuItem).where(
                    MenuItem.id.in_([c.component_item_id for c in components]),
                    MenuItem.tenant_id == tenant_id,
                )
            )
        )
        .scalars()
        .all()
    }
    for comp in components:
        comp_item = component_items.get(comp.component_item_id)
        if comp_item is None:  # pragma: no cover - FK guarantees this in practice
            continue
        await orders_service._add_line_with_movement(
            session=session,
            order=order,
            tenant_id=tenant_id,
            store_id=store_id,
            line_payload=OrderLineCreate(
                menu_item_id=comp.component_item_id,
                qty=comp.qty,
                unit_price=Decimal("0"),
                notes=None,
                kitchen_station=_resolve_kitchen_station(comp_item),
            ),
            get_placeholder=get_placeholder,
            occurred_at=occurred_at,
            combo_parent_id=parent_line.id,
        )


async def update_line_qty(
    session: AsyncSession,
    line_id: uuid.UUID,
    payload: LineUpdateRequest,
    *,
    tenant_id: uuid.UUID,
) -> OrderResponse:
    line = await _load_line(session, line_id, tenant_id)
    order = await orders_service._load_order_with_relations(
        session, line.order_id, tenant_id
    )
    _guard_order_open(order)

    before_qty = line.qty
    line.qty = payload.qty
    line.line_total = payload.qty * line.unit_price
    await session.flush()
    _guard_not_below_paid(order)
    await audit(
        session,
        action="pos_order.line_qty_changed",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=payload.actor_id,
        target=("order_lines", line.id),
        before={"qty": str(before_qty)},
        after={"qty": str(payload.qty)},
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.line_updated",
        session_id=order.table_session_id,
        payload={"order_id": str(order.id), "line_id": str(line.id)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return await _respond(session, order)


async def void_line(
    session: AsyncSession,
    line_id: uuid.UUID,
    payload: LineVoidRequest,
    *,
    tenant_id: uuid.UUID,
    principal: PosPrincipal | None = None,
) -> OrderResponse:
    stub = await _load_line(session, line_id, tenant_id)
    order = await orders_service._load_order_with_relations(
        session, stub.order_id, tenant_id
    )
    _guard_order_open(order)
    # 退菜 is a gated action: the actor's role must hold VOID_LINE, or a manager
    # authorizes inline. Raises 403 otherwise.
    actor_id, via = await pos_auth_service.authorize_sensitive(
        session,
        tenant_id=tenant_id,
        principal=principal,
        action=SensitiveAction.VOID_LINE,
        override_employee_id=payload.override.employee_id if payload.override else None,
        override_pin=payload.override.pin if payload.override else None,
    )
    # Grab the instance that lives in order.lines so removing it from the
    # collection triggers the delete-orphan cascade cleanly.
    line = next((ln for ln in order.lines if ln.id == line_id), None)
    if line is None:  # pragma: no cover - identity map guarantees presence
        raise NotFoundError(
            message=f"order line {line_id} not found",
            details={"line_id": str(line_id)},
        )

    snapshot = {
        "menu_item_id": str(line.menu_item_id),
        "qty": str(line.qty),
        "unit_price": str(line.unit_price),
    }
    # 套餐組合: voiding the combo's own line takes its zero-price component
    # tickets with it — the kitchen shouldn't keep cooking sides for a combo
    # that just got pulled.
    children = [ln for ln in order.lines if ln.combo_parent_id == line.id]
    for child in children:
        await _reverse_stock_and_remove(session, order, child)
    await _reverse_stock_and_remove(session, order, line)
    await session.flush()
    _guard_not_below_paid(order)
    await audit(
        session,
        action="pos_order.line_voided",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=actor_id,  # who authorized (self or the override manager)
        target=("orders", order.id),
        before=snapshot,
        after={"authorized_via": via},
        reason=payload.reason,
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.line_voided",
        session_id=order.table_session_id,
        payload={"order_id": str(order.id), "line_id": str(line_id)},
    )
    return await _respond(session, order)


async def apply_discount(
    session: AsyncSession,
    session_id: uuid.UUID,
    payload: DiscountApplyRequest,
    *,
    tenant_id: uuid.UUID,
    principal: PosPrincipal | None = None,
) -> OrderResponse:
    """折扣 — attach a percent/amount discount to the session's open order.

    Gated like 退菜. The discount row flows into ``_compute_net_revenue`` at
    checkout automatically (same stack the till uses), so no separate total math.
    """
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _guard_order_open(order)
    if not order.lines:
        raise ValidationError("空訂單不能套用折扣")

    actor_id, via = await pos_auth_service.authorize_sensitive(
        session,
        tenant_id=tenant_id,
        principal=principal,
        action=SensitiveAction.APPLY_DISCOUNT,
        override_employee_id=payload.override.employee_id if payload.override else None,
        override_pin=payload.override.pin if payload.override else None,
    )

    # Append through the relationship (not bare session.add) so the loaded
    # ``order.discounts`` collection stays current — the below-paid guard and
    # the response are computed from this in-memory order.
    order.discounts.append(
        OrderDiscount(
            tenant_id=tenant_id,
            order_id=order.id,
            kind=DiscountKind(payload.kind),
            value=payload.value,
            reason=payload.reason,
            applied_by=actor_id,
        )
    )
    await session.flush()
    _guard_not_below_paid(order)
    await audit(
        session,
        action="pos_order.discount_applied",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=actor_id,
        target=("orders", order.id),
        after={"kind": payload.kind, "value": str(payload.value), "authorized_via": via},
        reason=payload.reason,
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.discount_applied",
        table_id=ts.table_id,
        session_id=ts.id,
        payload={"order_id": str(order.id)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return await _respond(session, order)


_MONEY_Q = Decimal("0.01")


def amount_due(order: Order) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Single source of the till math: (gross, discount_total, service_charge, due).

    due = discount-stacked net + 服務費 (rate x gross). Quote, checkout,
    partial payments, and the sales report all call THIS — one number,
    zero divergence.
    """
    gross = sum((ln.line_total for ln in order.lines), Decimal("0"))
    discounted = orders_service._compute_net_revenue(order)
    charge = (gross * (order.service_charge_rate or Decimal("0"))).quantize(_MONEY_Q)
    return gross, gross - discounted, charge, discounted + charge


def _paid_so_far(order: Order) -> Decimal:
    return sum((p.amount for p in order.payments), Decimal("0"))


def _build_quote(order: Order) -> CheckoutQuote:
    gross, discount_total, charge, due = amount_due(order)
    paid = _paid_so_far(order)
    return CheckoutQuote(
        gross=gross,
        discount_total=discount_total,
        service_charge=charge,
        net=due,
        paid=paid,
        remaining=due - paid,
        auto_discount=next((d.reason for d in order.discounts if d.rule_id is not None), None),
    )


def _guard_not_below_paid(order: Order) -> None:
    """A bill that has taken partial payments must never drop below what was
    already collected — otherwise checkout would compute a negative total and
    instruct the till to pay money out. Void the payment first (refund flow),
    then reduce the bill."""
    _g, _d, _c, due = amount_due(order)
    paid = _paid_so_far(order)
    if due < paid:
        raise ConflictError(
            message=f"應收 {due} 低於已收 {paid} — 已收款的帳單不能再降價, 請先處理退款",
            details={"due": str(due), "paid": str(paid)},
        )


async def _auto_apply_rule(
    session: AsyncSession, order: Order, *, tenant_id: uuid.UUID
) -> None:
    """自動折扣規則 (docs/22 #10) — apply the best matching rule, once.

    Called from every money path (quote / checkout / 拆單首筆 / 外帶 / 線上
    外帶取件) so what the quote shows is exactly what the till charges. The
    applied row is an ordinary ``OrderDiscount`` tagged ``rule_id`` — the
    ``amount_due`` stack does all the math, and the tag doubles as the
    apply-once marker. Skips (silently, a promo is a bonus not an error):
    already applied / order already took payments (拆單進行中不改價, keeps
    ``_guard_not_below_paid`` unbreachable) / empty order / no match. Once
    applied the row stays even if later voids drop the bill below a 滿額
    threshold — the customer keeps the promised promo.
    """
    if any(d.rule_id is not None for d in order.discounts):
        return
    if order.payments or not order.lines:
        return
    rules = await discount_rule_service.active_rules_for_store(
        session, tenant_id=tenant_id, store_id=order.store_id
    )
    if not rules:
        return
    gross = sum((ln.line_total for ln in order.lines), Decimal("0"))
    rule = discount_rule_service.best_rule(rules, gross, discount_rule_service.taipei_now())
    if rule is None:
        return
    # Append through the relationship (not bare session.add) so the loaded
    # collection stays current — same rule as apply_discount above.
    order.discounts.append(
        OrderDiscount(
            tenant_id=tenant_id,
            order_id=order.id,
            kind=rule.kind,
            value=rule.value,
            reason=f"自動折扣: {rule.name}",
            rule_id=rule.id,
        )
    )
    await session.flush()
    await audit(
        session,
        action="pos_order.auto_discount_applied",
        tenant_id=tenant_id,
        store_id=order.store_id,
        target=("orders", order.id),
        after={
            "rule_id": str(rule.id),
            "name": rule.name,
            "kind": rule.kind.value,
            "value": str(rule.value),
        },
    )


async def merge_sessions(
    session: AsyncSession,
    target_session_id: uuid.UUID,
    payload: TableSessionMerge,
    *,
    tenant_id: uuid.UUID,
) -> OrderResponse:
    """併桌 — fold ``source_session_id``'s bill into ``target_session_id``'s.

    Guards (all 409, all before any mutation):
      - both sessions open, same store
      - not merging a session into itself
      - source order carries no payments yet (拆單 already in progress on the
        source bill is a distinct, unsupported case — split it fully or not
        at all, never straddle two live bills)
      - target order isn't already below-paid-guarded territory (merging more
        lines in can only raise the total, so this can't actually trip, but
        we still route through the shared amount_due path for one code path)

    Source lines move onto the target order (server-kept price snapshots,
    kitchen state, everything); the source order is marked VOIDED (never
    deleted — orders are financial ledger) and the source table session is
    cancelled, freeing that physical table.
    """
    if target_session_id == payload.source_session_id:
        raise ConflictError(message="cannot merge a session into itself", details={})

    target_ts = await _load_open_session(session, target_session_id, tenant_id)
    source_ts = await _load_open_session(session, payload.source_session_id, tenant_id)
    if source_ts.store_id != target_ts.store_id:
        raise ConflictError(
            message="cannot merge sessions across stores",
            details={"source_store": str(source_ts.store_id), "target_store": str(target_ts.store_id)},
        )

    target_order = await _get_or_create_session_order(session, target_ts, tenant_id=tenant_id)

    source_order = (
        await session.execute(
            select(Order).where(
                Order.table_session_id == source_ts.id,
                Order.status == OrderStatus.OPEN,
                Order.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    if source_order is not None:
        source_order = await orders_service._load_order_with_relations(
            session, source_order.id, tenant_id
        )
        if source_order.payments:
            raise ConflictError(
                message="來源訂單已收部分款項, 無法併桌 — 請先結清或改用轉桌",
                details={"source_session_id": str(source_ts.id)},
            )
        target_order = await orders_service._load_order_with_relations(
            session, target_order.id, tenant_id
        )
        # Re-home every line onto the target order. Iterate over a snapshot —
        # mutating .lines while iterating it would skip entries.
        moved = list(source_order.lines)
        for line in moved:
            source_order.lines.remove(line)
            line.order_id = target_order.id
            target_order.lines.append(line)
        source_order.status = OrderStatus.VOIDED
        await session.flush()
    else:
        moved = []

    source_ts.status = TableSessionStatus.CANCELLED
    source_ts.closed_at = datetime.now(UTC)
    await session.flush()

    await audit(
        session,
        action="table_session.merged",
        tenant_id=tenant_id,
        store_id=target_ts.store_id,
        actor_id=payload.actor_id,
        target=("table_sessions", target_ts.id),
        before={"source_session_id": str(source_ts.id), "lines_moved": len(moved)},
        after={"target_session_id": str(target_ts.id)},
        reason=payload.reason,
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=target_ts.store_id,
        event_type="session.merged",
        table_id=target_ts.table_id,
        session_id=target_ts.id,
        payload={
            "source_session_id": str(source_ts.id),
            "source_table_id": str(source_ts.table_id),
            "lines_moved": len(moved),
        },
    )
    target_order = await orders_service._load_order_with_relations(
        session, target_order.id, tenant_id
    )
    return await _respond(session, target_order)


async def quote(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
) -> CheckoutQuote:
    """Amount due for the open order (discounts + 服務費 + partial payments
    applied) — checkout UI reads this instead of doing money math client-side.

    Also runs the 自動折扣規則 pass (idempotent — apply-once via ``rule_id``)
    so the number the customer is quoted is the number the till will charge.
    """
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    await _auto_apply_rule(session, order, tenant_id=tenant_id)
    return _build_quote(order).model_copy(
        update={"customer": await _customer_brief(session, order)}
    )


async def set_service_charge(
    session: AsyncSession,
    session_id: uuid.UUID,
    payload: ServiceChargeRequest,
    *,
    tenant_id: uuid.UUID,
) -> CheckoutQuote:
    """Set/clear the 服務費 rate on the session's open order (0.1 = 10%)."""
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _guard_order_open(order)
    before = order.service_charge_rate
    order.service_charge_rate = payload.rate
    await session.flush()
    _guard_not_below_paid(order)
    await audit(
        session,
        action="pos_order.service_charge_set",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        before={"rate": str(before)},
        after={"rate": str(payload.rate)},
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.service_charge_set",
        table_id=ts.table_id,
        session_id=ts.id,
        payload={"order_id": str(order.id), "rate": str(payload.rate)},
    )
    return _build_quote(order).model_copy(
        update={"customer": await _customer_brief(session, order)}
    )


async def pay_partial(
    session: AsyncSession,
    session_id: uuid.UUID,
    payload: PartialPayRequest,
    *,
    tenant_id: uuid.UUID,
    messenger: LineMessenger | None = None,
) -> PartialPayResult:
    """拆單/分開結帳 — record a cash payment for part of the bill.

    When the running payments cover the amount due, the order and the seating
    close automatically (same as a full checkout).
    """
    ts = await _load_open_session(session, session_id, tenant_id)
    order = await _get_or_create_session_order(session, ts, tenant_id=tenant_id)
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _guard_order_open(order)
    if not order.lines:
        raise ValidationError("空訂單不能收款")

    await _auto_apply_rule(session, order, tenant_id=tenant_id)
    _gross, _disc, _charge, due = amount_due(order)
    remaining = due - _paid_so_far(order)
    if payload.amount > remaining:
        raise ValidationError(
            f"收款金額 {payload.amount} 超過剩餘應收 {remaining}",
            details={"remaining": str(remaining)},
        )
    if payload.tendered < payload.amount:
        raise ValidationError(
            f"insufficient cash: tendered {payload.tendered} < amount {payload.amount}"
        )
    change = payload.tendered - payload.amount

    now = datetime.now(UTC)
    session.add(
        OrderPayment(
            tenant_id=tenant_id,
            order_id=order.id,
            method=PaymentMethod.CASH,
            amount=payload.amount,
            fee_amount=Decimal("0"),
            paid_at=now,
        )
    )
    remaining_after = remaining - payload.amount
    closed = remaining_after <= Decimal("0")
    if closed:
        order.status = OrderStatus.CLOSED
        order.closed_at = now
        ts.status = TableSessionStatus.CLOSED
        ts.closed_at = now
    await session.flush()
    points_earned = Decimal("0")
    if closed:
        points_earned = await _settle_member_loyalty(
            session, order, closed_dt=now, messenger=messenger
        )

    await audit(
        session,
        action="pos_order.partial_payment",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        after={
            "amount": str(payload.amount),
            "remaining": str(remaining_after),
            "closed": closed,
        },
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.checkout" if closed else "order.partial_payment",
        table_id=ts.table_id,
        session_id=ts.id,
        payload={"order_id": str(order.id), "remaining": str(remaining_after)},
    )
    return PartialPayResult(
        paid_amount=payload.amount,
        change=change,
        remaining=remaining_after,
        closed=closed,
        points_earned=points_earned,
    )


async def takeout_sale(
    session: AsyncSession,
    payload: TakeoutSaleRequest,
    *,
    tenant_id: uuid.UUID,
    messenger: LineMessenger | None = None,
) -> CheckoutResult:
    """外帶快速單 (iCHEF 快速結帳): build + pay + close in one transaction.

    No table session — the order stands alone as TAKEOUT/POS. Lines take the
    server-side menu price snapshot and run the same BOM/KDS path as dine-in;
    cash settles immediately and the receipt (with change) comes back in one
    round trip. Insufficient cash rolls the whole thing back (single txn).
    """
    ts_now = datetime.now(UTC)
    member = (
        await _load_member(session, payload.customer_id, tenant_id)
        if payload.customer_id is not None
        else None
    )
    order = Order(
        tenant_id=tenant_id,
        store_id=payload.store_id,
        customer_id=member.id if member is not None else None,
        order_no=f"TO-{uuid7().hex[:12]}",
        business_date=datetime.now(_TPE).date(),
        status=OrderStatus.OPEN,
        order_type=OrderType.TAKEOUT,
        channel=OrderChannel.POS,
    )
    session.add(order)
    await session.flush()

    placeholder: dict[str, Ingredient] = {}

    async def _get_placeholder() -> Ingredient:
        if "ing" not in placeholder:
            placeholder["ing"] = await orders_service._placeholder_ingredient(
                session, tenant_id, payload.store_id
            )
        return placeholder["ing"]

    for item_req in payload.items:
        item = (
            await session.execute(
                select(MenuItem).where(
                    MenuItem.id == item_req.menu_item_id,
                    MenuItem.tenant_id == tenant_id,
                    MenuItem.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if item is None:
            raise NotFoundError(
                message=f"menu item {item_req.menu_item_id} not found",
                details={"menu_item_id": str(item_req.menu_item_id)},
            )
        _guard_available_now(item)
        await orders_service._add_line_with_movement(
            session=session,
            order=order,
            tenant_id=tenant_id,
            store_id=payload.store_id,
            line_payload=OrderLineCreate(
                menu_item_id=item_req.menu_item_id,
                qty=item_req.qty,
                unit_price=item.price,  # server-side snapshot
                notes=item_req.notes,
                kitchen_station=_resolve_kitchen_station(item),  # takeout still cooks
            ),
            get_placeholder=_get_placeholder,
            occurred_at=ts_now,
        )

    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    await _auto_apply_rule(session, order, tenant_id=tenant_id)
    total = orders_service._compute_net_revenue(order)
    if payload.tendered < total:
        raise ValidationError(
            f"insufficient cash: tendered {payload.tendered} < total {total}"
        )
    change = payload.tendered - total

    session.add(
        OrderPayment(
            tenant_id=tenant_id,
            order_id=order.id,
            method=PaymentMethod.CASH,
            amount=total,
            fee_amount=Decimal("0"),
            paid_at=ts_now,
        )
    )
    _apply_invoice_info(order, payload)
    order.status = OrderStatus.CLOSED
    order.closed_at = ts_now
    await session.flush()
    points_earned = await _settle_member_loyalty(
        session, order, closed_dt=ts_now, messenger=messenger
    )
    if member is not None:
        await audit(
            session,
            action="pos.order.customer_bound",
            tenant_id=tenant_id,
            store_id=payload.store_id,
            actor_id=payload.actor_id,
            target=("orders", order.id),
            before={"customer_id": None},
            after={"customer_id": str(member.id), "via": "takeout_sale"},
        )

    await audit(
        session,
        action="pos_order.takeout_sale",
        tenant_id=tenant_id,
        store_id=payload.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        after={
            "total": str(total),
            "tendered": str(payload.tendered),
            "change": str(change),
            "items": len(payload.items),
        },
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=payload.store_id,
        event_type="order.takeout_sale",
        payload={"order_id": str(order.id), "total": str(total)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return CheckoutResult(
        order=await _respond(session, order),
        total=total,
        tendered=payload.tendered,
        change=change,
        points_earned=points_earned,
    )


# ──────────────────────────────────────────────────────────────────────────
# 線上外帶 (order-ahead pickup — no table, pay at counter)
# ──────────────────────────────────────────────────────────────────────────


async def create_online_takeout(
    session: AsyncSession,
    payload: OnlineTakeoutRequest,
    *,
    tenant_id: uuid.UUID,
) -> OnlineTakeoutResult:
    """線上外帶: customer builds + submits their own order from their phone.

    Stays ``OPEN`` — no payment gateway yet (🔴 in docs/22), so this is
    order-ahead / pay-at-counter. Staff sees it land on their 外帶待取 panel
    and settles it via ``collect_online_takeout`` when the customer arrives.
    """
    now = datetime.now(UTC)
    is_kiosk = payload.source == "kiosk"
    contact = (
        f"{payload.contact_name} / {payload.contact_phone}"
        if payload.contact_name and payload.contact_phone
        else "現場 Kiosk 自助"
    )
    order = Order(
        tenant_id=tenant_id,
        store_id=payload.store_id,
        # KS- prefix so staff can tell a walk-up kiosk order from a remote
        # online order at a glance on the 外帶待取 panel / pickup board.
        order_no=f"{'KS' if is_kiosk else 'OT'}-{uuid7().hex[:12]}",
        business_date=datetime.now(_TPE).date(),
        status=OrderStatus.OPEN,
        order_type=OrderType.TAKEOUT,
        channel=OrderChannel.TABLET if is_kiosk else OrderChannel.ONLINE,
        pickup_at=payload.pickup_at,
        notes=contact + (f" — {payload.notes}" if payload.notes else ""),
    )
    session.add(order)
    await session.flush()

    placeholder: dict[str, Ingredient] = {}

    async def _get_placeholder() -> Ingredient:
        if "ing" not in placeholder:
            placeholder["ing"] = await orders_service._placeholder_ingredient(
                session, tenant_id, payload.store_id
            )
        return placeholder["ing"]

    for item_req in payload.items:
        item = (
            await session.execute(
                select(MenuItem).where(
                    MenuItem.id == item_req.menu_item_id,
                    MenuItem.tenant_id == tenant_id,
                    MenuItem.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if item is None:
            raise NotFoundError(
                message=f"menu item {item_req.menu_item_id} not found",
                details={"menu_item_id": str(item_req.menu_item_id)},
            )
        _guard_available_now(item)
        await orders_service._add_line_with_movement(
            session=session,
            order=order,
            tenant_id=tenant_id,
            store_id=payload.store_id,
            line_payload=OrderLineCreate(
                menu_item_id=item_req.menu_item_id,
                qty=item_req.qty,
                unit_price=item.price,
                notes=item_req.notes,
                kitchen_station=_resolve_kitchen_station(item),
            ),
            get_placeholder=_get_placeholder,
            occurred_at=now,
        )

    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    _gross, _disc, _charge, due = amount_due(order)
    await audit(
        session,
        action="pos_order.online_takeout_created",
        tenant_id=tenant_id,
        store_id=payload.store_id,
        target=("orders", order.id),
        after={
            "contact_name": payload.contact_name,
            "pickup_at": payload.pickup_at.isoformat() if payload.pickup_at else None,
            "estimated_total": str(due),
        },
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=payload.store_id,
        event_type="order.online_takeout_created",
        payload={"order_id": str(order.id), "estimated_total": str(due)},
    )
    return OnlineTakeoutResult(order=await _respond(session, order), estimated_total=due)


# The 外帶待取 flow serves both remote online orders and in-store kiosk
# self-service orders (P9.1) — same panel, same 叫號, same cash collect.
_PICKUP_CHANNELS = (OrderChannel.ONLINE, OrderChannel.TABLET)


async def list_pending_online_takeout(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
) -> list[OrderResponse]:
    """外帶待取面板: OPEN 線上外帶/Kiosk 自助單, oldest first (FIFO pickup queue)."""
    stmt = (
        select(Order)
        .where(
            Order.tenant_id == tenant_id,
            Order.store_id == store_id,
            Order.status == OrderStatus.OPEN,
            Order.order_type == OrderType.TAKEOUT,
            Order.channel.in_(_PICKUP_CHANNELS),
            Order.deleted_at.is_(None),
        )
        .order_by(Order.opened_at)
    )
    orders = (await session.execute(stmt)).scalars().all()
    loaded = [
        await orders_service._load_order_with_relations(session, o.id, tenant_id) for o in orders
    ]
    return [orders_service.order_to_response(o) for o in loaded]


async def call_for_pickup(
    session: AsyncSession,
    order_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
) -> OrderResponse:
    """取餐叫號: mark a ready 線上外帶單 as called — it appears on the public
    pickup board until collected. Doesn't touch payment/status; staff still
    calls ``collect_online_takeout`` separately when the customer arrives."""
    order = await orders_service._load_order_with_relations(session, order_id, tenant_id)
    if order.channel not in _PICKUP_CHANNELS or order.order_type != OrderType.TAKEOUT:
        raise NotFoundError(
            message=f"order {order_id} is not a pending online-takeout order",
            details={"order_id": str(order_id)},
        )
    _guard_order_open(order)

    order.pickup_called_at = datetime.now(UTC)
    await session.flush()
    await audit(
        session,
        action="pos_order.pickup_called",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=actor_id,
        target=("orders", order.id),
        after={"order_no": order.order_no},
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.pickup_called",
        payload={"order_id": str(order.id)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return await _respond(session, order)


async def list_pickup_board(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    store_id: uuid.UUID,
    limit: int = 20,
) -> list[PickupBoardEntry]:
    """取餐叫號看板: recently-called, still-uncollected orders, newest first.

    Source of truth is ``orders`` itself (``pickup_called_at IS NOT NULL`` +
    ``status = OPEN``) — an order drops off the moment it's collected/closed.
    The WS event is only a wake-up-and-refetch signal for the display, per
    the ``order_events`` design (never trust the event payload for display).
    """
    stmt = (
        select(Order)
        .where(
            Order.tenant_id == tenant_id,
            Order.store_id == store_id,
            Order.status == OrderStatus.OPEN,
            Order.pickup_called_at.is_not(None),
            Order.deleted_at.is_(None),
        )
        .order_by(Order.pickup_called_at.desc())
        .limit(limit)
    )
    orders = (await session.execute(stmt)).scalars().all()
    return [
        PickupBoardEntry(order_no=o.order_no, called_at=o.pickup_called_at)
        for o in orders
        if o.pickup_called_at is not None
    ]


async def collect_online_takeout(
    session: AsyncSession,
    order_id: uuid.UUID,
    payload: CollectOnlineTakeoutRequest,
    *,
    tenant_id: uuid.UUID,
    messenger: LineMessenger | None = None,
) -> CheckoutResult:
    """顧客到店取件付款 — settle a pending 線上外帶單 in cash and close it.

    ``payload.customer_id`` (optional) binds the member who reported their
    phone at pickup, so this order earns points."""
    order = await orders_service._load_order_with_relations(session, order_id, tenant_id)
    if order.channel not in _PICKUP_CHANNELS or order.order_type != OrderType.TAKEOUT:
        raise NotFoundError(
            message=f"order {order_id} is not a pending online-takeout order",
            details={"order_id": str(order_id)},
        )
    _guard_order_open(order)

    if payload.customer_id is not None and payload.customer_id != order.customer_id:
        member = await _load_member(session, payload.customer_id, tenant_id)
        before_customer = order.customer_id
        order.customer_id = member.id
        await session.flush()
        await audit(
            session,
            action="pos.order.customer_bound",
            tenant_id=tenant_id,
            store_id=order.store_id,
            actor_id=payload.actor_id,
            target=("orders", order.id),
            before={"customer_id": str(before_customer) if before_customer else None},
            after={"customer_id": str(member.id), "via": "online_takeout_collect"},
        )

    await _auto_apply_rule(session, order, tenant_id=tenant_id)
    _gross, _disc, _charge, due = amount_due(order)
    if due < Decimal("0"):  # pragma: no cover - defensive, see _guard_not_below_paid elsewhere
        raise ConflictError(message="due is negative", details={"due": str(due)})
    if payload.tendered < due:
        raise ValidationError(f"insufficient cash: tendered {payload.tendered} < total {due}")
    change = payload.tendered - due

    now = datetime.now(UTC)
    session.add(
        OrderPayment(
            tenant_id=tenant_id,
            order_id=order.id,
            method=PaymentMethod.CASH,
            amount=due,
            fee_amount=Decimal("0"),
            paid_at=now,
        )
    )
    _apply_invoice_info(order, payload)
    order.status = OrderStatus.CLOSED
    order.closed_at = now
    await session.flush()
    points_earned = await _settle_member_loyalty(
        session, order, closed_dt=now, messenger=messenger
    )

    await audit(
        session,
        action="pos_order.online_takeout_collected",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        after={"total": str(due), "tendered": str(payload.tendered), "change": str(change)},
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.online_takeout_collected",
        payload={"order_id": str(order.id)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return CheckoutResult(
        order=await _respond(session, order),
        total=due,
        tendered=payload.tendered,
        change=change,
        points_earned=points_earned,
    )


async def checkout_cash(
    session: AsyncSession,
    session_id: uuid.UUID,
    payload: CheckoutCashRequest,
    *,
    tenant_id: uuid.UUID,
    messenger: LineMessenger | None = None,
) -> CheckoutResult:
    ts = await _load_open_session(session, session_id, tenant_id)
    order = (
        await session.execute(
            select(Order).where(
                Order.table_session_id == ts.id,
                Order.status == OrderStatus.OPEN,
                Order.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if order is None:
        raise ConflictError(
            message="no open order to check out for this session",
            details={"session_id": str(session_id)},
        )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    if not order.lines:
        raise ValidationError("cannot check out an empty order")

    await _auto_apply_rule(session, order, tenant_id=tenant_id)
    # Settle whatever is still owed: discount stack + 服務費 minus partial payments.
    _gross, _disc, _charge, due = amount_due(order)
    total = due - _paid_so_far(order)
    if total < Decimal("0"):
        raise ConflictError(
            message="已收款超過應收, 請先處理退款再結帳",
            details={"due": str(due), "paid": str(_paid_so_far(order))},
        )
    if payload.tendered < total:
        raise ValidationError(
            f"insufficient cash: tendered {payload.tendered} < total {total}"
        )
    change = payload.tendered - total

    now = datetime.now(UTC)
    session.add(
        OrderPayment(
            tenant_id=tenant_id,
            order_id=order.id,
            method=PaymentMethod.CASH,
            amount=total,
            fee_amount=Decimal("0"),
            paid_at=now,
        )
    )
    _apply_invoice_info(order, payload)
    order.status = OrderStatus.CLOSED
    order.closed_at = now
    ts.status = TableSessionStatus.CLOSED
    ts.closed_at = now
    await session.flush()
    points_earned = await _settle_member_loyalty(
        session, order, closed_dt=now, messenger=messenger
    )

    await audit(
        session,
        action="pos_order.checked_out_cash",
        tenant_id=tenant_id,
        store_id=order.store_id,
        actor_id=payload.actor_id,
        target=("orders", order.id),
        after={
            "total": str(total),
            "tendered": str(payload.tendered),
            "change": str(change),
        },
    )
    await record_event(
        session,
        tenant_id=tenant_id,
        store_id=order.store_id,
        event_type="order.checkout",
        table_id=ts.table_id,
        session_id=ts.id,
        payload={"order_id": str(order.id), "total": str(total)},
    )
    order = await orders_service._load_order_with_relations(session, order.id, tenant_id)
    return CheckoutResult(
        order=await _respond(session, order),
        total=total,
        tendered=payload.tendered,
        change=change,
        points_earned=points_earned,
    )


# ──────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────


async def _load_line(
    session: AsyncSession, line_id: uuid.UUID, tenant_id: uuid.UUID
) -> OrderLine:
    row = (
        await session.execute(
            select(OrderLine).where(
                OrderLine.id == line_id,
                OrderLine.tenant_id == tenant_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(
            message=f"order line {line_id} not found",
            details={"line_id": str(line_id)},
        )
    return row


def _guard_order_open(order: Order) -> None:
    if order.status != OrderStatus.OPEN:
        raise ConflictError(
            message=f"order is {order.status.value}, cannot modify lines",
            details={"current": order.status.value},
        )


async def _reverse_stock_and_remove(session: AsyncSession, order: Order, line: OrderLine) -> None:
    """退菜 for one line: reverse its stock consumption (append-only ledger —
    add inverse rows, never mutate the originals) and remove it from the
    order (delete-orphan cascade also drops its OrderLineModifier rows)."""
    movements = (
        await session.execute(
            select(StockMovement).where(
                StockMovement.source_table == "order_lines",
                StockMovement.source_id == line.id,
                StockMovement.movement_type == MovementType.SALE_CONSUME,
            )
        )
    ).scalars().all()
    for mv in movements:
        session.add(
            StockMovement(
                tenant_id=order.tenant_id,
                store_id=mv.store_id,
                ingredient_id=mv.ingredient_id,
                movement_type=MovementType.ADJUSTMENT_IN,
                qty=-mv.qty,  # -(-x) = +x → restore stock
                source_table="order_line_voids",
                source_id=line.id,
                occurred_at=datetime.now(UTC),
                note=f"退菜 reversal of movement {mv.id}",
            )
        )
    order.lines.remove(line)  # delete-orphan cascade removes the row on flush


__all__ = [
    "add_line",
    "amount_due",
    "apply_discount",
    "call_for_pickup",
    "checkout_cash",
    "collect_online_takeout",
    "create_online_takeout",
    "get_session_order",
    "list_pending_online_takeout",
    "list_pickup_board",
    "merge_sessions",
    "pay_partial",
    "quote",
    "set_service_charge",
    "takeout_sale",
    "update_line_qty",
    "void_line",
]
