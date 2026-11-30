"""FastAPI router for ``/orders`` — order lifecycle endpoints.

This module wires HTTP → service. All business logic, transactions, and
ledger writes live in ``restaurant_api.services.orders_service``; the
router's job is request parsing, dependency injection, and shaping the
response.

Mounting: this module imports ``restaurant_api.main.app`` and calls
``app.include_router(router)`` at import time. The orchestrator wires
this in via ``from restaurant_api.routers import orders  # noqa: F401``
at the bottom of main.py (or via any side-effect import). Tests import
the app and the router is therefore active without further wiring.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from ..api.deps import DbSession, Messenger, TenantId
from ..api.errors import DomainError, ErrorBody, domain_error_handler
from ..api.staff_auth import Staff, require_staff, require_store_access
from ..schemas.orders import (
    OrderCloseRequest,
    OrderCreateRequest,
    OrderRefundRequest,
    OrderRefundResponse,
    OrderResponse,
    OrderVoidRequest,
)
from ..services import orders_service

# Router-level gate: EVERY /orders endpoint (present and future) needs a login —
# 店長後台 cookie or POS bearer token. Handlers that need the identity (store
# scoping, sensitive-action authorization) also take ``Staff``; FastAPI caches
# the dependency per request so ``require_staff`` still runs once.
router = APIRouter(
    prefix="/orders",
    tags=["orders"],
    dependencies=[Depends(require_staff)],
)


@router.post(
    "",
    response_model=None,  # we hand-build the response to control the status code
    status_code=status.HTTP_201_CREATED,
    summary="Create a new order (or replay idempotently by external_pos_id).",
)
async def create_order_endpoint(
    payload: OrderCreateRequest,
    session: DbSession,
    tenant_id: TenantId,
    messenger: Messenger,
    staff: Staff,
) -> JSONResponse:
    """``POST /orders`` — create or idempotently replay.

    POS staff may only create orders for their own store (403 otherwise);
    admin may create for any store.

    When ``external_pos_id`` matches an existing order for this
    (tenant, store) tuple, we return that order with HTTP 200 instead of
    creating a duplicate. Brand-new orders return 201.
    """
    require_store_access(staff, payload.store_id)
    response, created = await orders_service.create_order(
        session=session, payload=payload, tenant_id=tenant_id, messenger=messenger,
    )
    code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return JSONResponse(
        status_code=code,
        content=response.model_dump(mode="json"),
    )


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Fetch one order with its lines, discounts, and payments.",
)
async def get_order_endpoint(
    order_id: uuid.UUID,
    session: DbSession,
    tenant_id: TenantId,
    staff: Staff,
) -> OrderResponse:
    await orders_service.ensure_order_access(session, order_id, staff)
    return await orders_service.get_order(
        session=session, order_id=order_id, tenant_id=tenant_id,
    )


@router.post(
    "/{order_id}/close",
    response_model=OrderResponse,
    summary="Close an open order — sets status=closed and stamps closed_at.",
)
async def close_order_endpoint(
    order_id: uuid.UUID,
    payload: OrderCloseRequest,
    session: DbSession,
    tenant_id: TenantId,
    messenger: Messenger,
    staff: Staff,
) -> OrderResponse:
    await orders_service.ensure_order_access(session, order_id, staff)
    return await orders_service.close_order(
        session=session,
        order_id=order_id,
        tenant_id=tenant_id,
        closed_at=payload.closed_at,
        messenger=messenger,
    )


@router.post(
    "/{order_id}/void",
    response_model=OrderResponse,
    summary="Void an order — reverses stock; gated like refund (manager PIN / admin).",
)
async def void_order_endpoint(
    order_id: uuid.UUID,
    payload: OrderVoidRequest,
    session: DbSession,
    tenant_id: TenantId,
    staff: Staff,
) -> OrderResponse:
    """``POST /orders/{id}/void`` — sensitive, same gate as refund.

    Admin (店長後台) is pre-authorized. A POS employee needs a role holding the
    void permission (manager/owner) or an inline manager ``override`` PIN in the
    body; otherwise 403. The authorizing employee is the audit ``actor_id``.
    """
    await orders_service.ensure_order_access(session, order_id, staff)
    return await orders_service.void_order(
        session=session,
        order_id=order_id,
        tenant_id=tenant_id,
        reason=payload.reason,
        staff=staff,
        override_employee_id=payload.override.employee_id if payload.override else None,
        override_pin=payload.override.pin if payload.override else None,
    )


@router.post(
    "/{order_id}/refund",
    response_model=OrderRefundResponse,
    summary="Full refund of a CLOSED order — reverses tenders, 儲值, points; gated like 退菜.",
)
async def refund_order_endpoint(
    order_id: uuid.UUID,
    payload: OrderRefundRequest,
    session: DbSession,
    tenant_id: TenantId,
    staff: Staff,
) -> OrderRefundResponse:
    """``POST /orders/{id}/refund`` — CLOSED → REFUNDED.

    Authority comes from the ``Authorization: Bearer <POS token>`` principal
    (role must hold the void permission), an inline manager ``override``
    PIN in the body, or an admin (店長後台) cookie; otherwise 403.
    Non-CLOSED / already-refunded → 409.
    """
    await orders_service.ensure_order_access(session, order_id, staff)
    return await orders_service.refund_order(
        session=session,
        order_id=order_id,
        tenant_id=tenant_id,
        reason=payload.reason,
        staff=staff,
        override_employee_id=payload.override.employee_id if payload.override else None,
        override_pin=payload.override.pin if payload.override else None,
    )


# ──────────────────────────────────────────────────────────────────────────
# Self-mount on the shared FastAPI app + register the error envelope handler.
# Doing this at import time keeps main.py free of per-router wiring while
# still giving us the consistent ``{"error": {...}}`` envelope on 4xx/5xx.
# ──────────────────────────────────────────────────────────────────────────


def _ensure_envelope_handler() -> None:
    """Register the DomainError handler on the shared app exactly once.

    Without this, FastAPI's default HTTPException handler would serialise
    DomainError as ``{"detail": {...}}`` — we want ``{"error": {...}}``.
    """
    from ..main import app

    # Idempotent: only register if not already present.
    already = any(
        getattr(handler, "__wrapped_for_domain_error__", False)
        for handler in ((app.exception_handlers.get(DomainError) and [app.exception_handlers[DomainError]]) or [])
    )
    if already:
        return

    async def _handler(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, DomainError):
            return await domain_error_handler(request, exc)
        # Fallback (shouldn't happen — only registered for DomainError):
        body = ErrorBody(code="INTERNAL", message=str(exc)).model_dump()
        return JSONResponse(status_code=500, content={"error": body})

    _handler.__wrapped_for_domain_error__ = True  # type: ignore[attr-defined]
    app.add_exception_handler(DomainError, _handler)


def _mount() -> None:
    """Attach this router to the shared FastAPI app, idempotently."""
    from ..main import app

    for existing_route in app.router.routes:
        # Routes carry ``path`` attrs; we look for our prefix to avoid
        # double-mounting if this module is imported multiple times.
        if getattr(existing_route, "path", "").startswith("/orders"):
            return
    app.include_router(router)
    _ensure_envelope_handler()


# NOTE: ``_mount()`` is no longer called at import time — main.py mounts
# the router explicitly. Tests can call _mount() if they need to bootstrap
# without going through main.

__all__ = ["_mount", "router"]
