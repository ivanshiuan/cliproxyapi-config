"""FastAPI router — ``/reservations`` and ``/queue`` (front-of-house).

Two state machines (Reservation, WalkInQueueEntry) — one APIRouter per
prefix so the OpenAPI groupings stay clean. Both delegate to
``services/reservation_service`` for the actual logic; the router is
the thin parse-validate-respond layer.

State transitions are enforced server-side. The full transition graph
lives in ``schemas/reservations.RESERVATION_TRANSITIONS`` and
``QUEUE_TRANSITIONS`` — try a disallowed hop and you get a 409 with the
list of permitted next states in the error envelope.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Query, status

from ..api.deps import DbSession, Messenger, TenantId
from ..api.errors import AuthenticationError
from ..api.staff_auth import STAFF_ONLY, MaybeStaff
from ..models import QueueStatus, ReservationStatus
from ..schemas.orders import OrderResponse
from ..schemas.reservations import (
    QueueBoardResponse,
    QueueEntryResponse,
    QueueJoinRequest,
    QueuePreorderLineRequest,
    QueueSeatRequest,
    QueueSeatResult,
    QueueStatusPatch,
    ReservationCreate,
    ReservationResponse,
    ReservationStatusPatch,
)
from ..services import reservation_service

# Module-level Query() singletons (ruff B008 avoidance, FastAPI metadata kept).
_Q_STORE_ID = Query(default=None)
_Q_STORE_ID_REQ = Query()
_Q_RES_STATUS = Query(default=None)
_Q_QUEUE_STATUS = Query(default=None)
_Q_FROM_DT = Query(default=None)
_Q_TO_DT = Query(default=None)
_Q_LIMIT = Query(default=200, ge=1, le=500)


# ──────────────────────────────────────────────────────────────────────────
# /reservations
# ──────────────────────────────────────────────────────────────────────────

reservations_router = APIRouter(prefix="/reservations", tags=["reservations"])


@reservations_router.post(
    "",
    response_model=ReservationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="建立訂位 (booking starts in status=booked)",
)
async def create_reservation(
    payload: ReservationCreate,
    session: DbSession,
    tenant_id: TenantId,
) -> ReservationResponse:
    return await reservation_service.create_reservation(session, payload, tenant_id=tenant_id)


@reservations_router.get(
    "/{reservation_id}",
    dependencies=STAFF_ONLY,
    response_model=ReservationResponse,
    summary="查詢單筆訂位",
)
async def get_reservation(
    reservation_id: uuid.UUID,
    session: DbSession,
    tenant_id: TenantId,
) -> ReservationResponse:
    return await reservation_service.get_reservation(session, reservation_id, tenant_id=tenant_id)


@reservations_router.get(
    "",
    dependencies=STAFF_ONLY,
    response_model=list[ReservationResponse],
    summary="列出訂位 (依 store / status / 時間區間過濾)",
)
async def list_reservations(
    session: DbSession,
    tenant_id: TenantId,
    store_id: uuid.UUID | None = _Q_STORE_ID,
    res_status: ReservationStatus | None = _Q_RES_STATUS,
    from_dt: datetime | None = _Q_FROM_DT,
    to_dt: datetime | None = _Q_TO_DT,
    limit: int = _Q_LIMIT,
) -> list[ReservationResponse]:
    return await reservation_service.list_reservations(
        session,
        tenant_id=tenant_id,
        store_id=store_id,
        status=res_status,
        from_dt=from_dt,
        to_dt=to_dt,
        limit=limit,
    )


@reservations_router.patch(
    "/{reservation_id}/status",
    dependencies=STAFF_ONLY,
    response_model=ReservationResponse,
    summary="更新訂位狀態 (confirm/seat/complete/no_show/cancel)",
)
async def patch_reservation_status(
    reservation_id: uuid.UUID,
    payload: ReservationStatusPatch,
    session: DbSession,
    tenant_id: TenantId,
    messenger: Messenger,
) -> ReservationResponse:
    return await reservation_service.patch_reservation_status(
        session, reservation_id, payload, tenant_id=tenant_id, messenger=messenger
    )


# ──────────────────────────────────────────────────────────────────────────
# /queue (walk-in)
# ──────────────────────────────────────────────────────────────────────────

queue_router = APIRouter(prefix="/queue", tags=["queue"])


@queue_router.post(
    "",
    response_model=QueueEntryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="加入現場候位 (status=waiting)",
)
async def join_queue(
    payload: QueueJoinRequest,
    session: DbSession,
    tenant_id: TenantId,
) -> QueueEntryResponse:
    return await reservation_service.join_queue(session, payload, tenant_id=tenant_id)


@queue_router.get(
    "",
    dependencies=STAFF_ONLY,
    response_model=list[QueueEntryResponse],
    summary="列出候位 (依 store / status 過濾)",
)
async def list_queue(
    session: DbSession,
    tenant_id: TenantId,
    store_id: uuid.UUID | None = _Q_STORE_ID,
    queue_status: QueueStatus | None = _Q_QUEUE_STATUS,
    limit: int = _Q_LIMIT,
) -> list[QueueEntryResponse]:
    return await reservation_service.list_queue(
        session,
        tenant_id=tenant_id,
        store_id=store_id,
        status=queue_status,
        limit=limit,
    )


@queue_router.get(
    "/board",
    response_model=QueueBoardResponse,
    summary="公開候位看板 — 只有號碼/人數/狀態, 不含姓名電話 (顧客進度頁用)",
)
async def queue_board(
    session: DbSession,
    tenant_id: TenantId,
    store_id: uuid.UUID = _Q_STORE_ID_REQ,
) -> QueueBoardResponse:
    return await reservation_service.queue_board(session, tenant_id=tenant_id, store_id=store_id)


@queue_router.patch(
    "/{queue_id}/status",
    response_model=QueueEntryResponse,
    summary="更新候位狀態 (call/seat/abandon; 未登入只能自行取消 abandon)",
)
async def patch_queue_status(
    queue_id: uuid.UUID,
    payload: QueueStatusPatch,
    session: DbSession,
    tenant_id: TenantId,
    messenger: Messenger,
    staff: MaybeStaff,
) -> QueueEntryResponse:
    # Guests (the /waitlist page) may only cancel their own entry; calling or
    # seating a party is a host action and needs a staff login.
    if staff is None and payload.status != QueueStatus.ABANDONED:
        raise AuthenticationError("需要登入才能叫號或帶位")
    return await reservation_service.patch_queue_status(
        session, queue_id, payload, tenant_id=tenant_id, messenger=messenger
    )


@queue_router.post(
    "/{queue_id}/lines",
    dependencies=STAFF_ONLY,
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="候位先點餐 — 等待時先加點, 帶位時自動帶上桌",
)
async def add_preorder_line(
    queue_id: uuid.UUID,
    payload: QueuePreorderLineRequest,
    session: DbSession,
    tenant_id: TenantId,
) -> OrderResponse:
    return await reservation_service.add_queue_preorder_line(
        session, queue_id, payload, tenant_id=tenant_id
    )


@queue_router.post(
    "/{queue_id}/seat",
    dependencies=STAFF_ONLY,
    response_model=QueueSeatResult,
    summary="帶位入座 — 開桌 + 帶上候位先點的餐 + 標記已入座 (一次完成)",
)
async def seat_queue_entry(
    queue_id: uuid.UUID,
    payload: QueueSeatRequest,
    session: DbSession,
    tenant_id: TenantId,
) -> QueueSeatResult:
    return await reservation_service.seat_queue_entry(
        session, queue_id, payload, tenant_id=tenant_id
    )


# Module's public surface — main.py imports these.
__all__ = ["queue_router", "reservations_router"]
