"""Staff authentication — 店長後台 cookie OR POS bearer token.

Some endpoints (the legacy ``/orders`` ingest/lifecycle API) are used both by
the 店長後台 (shared-passcode cookie, ``api/auth.py``) and by floor staff (a
per-employee POS bearer token, ``api/pos_auth.py``). :func:`require_staff`
accepts either and tells the handler *which* one it got, so it can apply the
right rules (store scoping + sensitive-action gating for POS staff; admin is
chain-of-command above both).

Resolution order: valid admin cookie → valid POS bearer → 401.

This module sits above both ``auth`` and ``pos_auth`` (``pos_auth`` already
imports from ``auth``), which is why it is a separate file and not in ``auth``.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request, WebSocket

from ..config import get_settings
from ..models import EmployeeRole
from .auth import COOKIE_NAME, AdminPrincipal, verify_session_token
from .errors import AuthenticationError, AuthorizationError
from .pos_auth import PosPrincipal, verify_pos_token

StaffPrincipal = AdminPrincipal | PosPrincipal


def require_staff(
    admin_session: Annotated[str | None, Cookie(alias=COOKIE_NAME)] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> StaffPrincipal:
    """Dependency: admin cookie, else POS bearer token, else 401.

    Tests override this (``client`` fixture → ``AdminPrincipal()``); the auth
    tests use ``anon_client`` to exercise the real gate.
    """
    settings = get_settings()
    if admin_session and verify_session_token(admin_session, settings):
        return AdminPrincipal()
    if authorization and authorization.lower().startswith("bearer "):
        pos = verify_pos_token(authorization[7:].strip(), settings)
        if pos is not None:
            return pos
    raise AuthenticationError("需要登入 (店長後台 cookie 或 POS token)")


Staff = Annotated[StaffPrincipal, Depends(require_staff)]


def optional_staff(
    admin_session: Annotated[str | None, Cookie(alias=COOKIE_NAME)] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> StaffPrincipal | None:
    """Like :func:`require_staff` but returns ``None`` instead of 401.

    For endpoints shared by guests and staff where the handler narrows what a
    guest may do (e.g. a guest may only abandon their own queue entry).
    """
    try:
        return require_staff(admin_session, authorization)
    except AuthenticationError:
        return None


MaybeStaff = Annotated[StaffPrincipal | None, Depends(optional_staff)]

async def require_staff_in_store(request: Request, staff: Staff) -> StaffPrincipal:
    """Staff login + POS store scoping on the request's own ``store_id``.

    A POS token is bound to one store; if the caller names a different
    ``store_id`` (query string or JSON body) it gets 403. Admin is chain-wide.
    Endpoints addressed by a row id (``/tables/sessions/{id}``) aren't covered
    here — those ids are only discoverable through the store-scoped lists.
    """
    if not isinstance(staff, PosPrincipal):
        return staff
    named: list[str] = []
    if q := request.query_params.get("store_id"):
        named.append(q)
    if request.headers.get("content-type", "").startswith("application/json"):
        raw = await request.body()  # cached by Starlette; the endpoint re-reads it
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("store_id"), str):
            named.append(body["store_id"])
    if any(s.lower() != str(staff.store_id) for s in named):
        raise AuthorizationError("無權操作其他門市的資料")
    return staff


# Router-level gate: ``APIRouter(dependencies=STAFF_ONLY)`` — login + store scope.
STAFF_ONLY = [Depends(require_staff_in_store)]

# POS roles trusted with money / record-erasing back-office actions.
_MANAGER_ROLES = frozenset({EmployeeRole.OWNER, EmployeeRole.MANAGER})


def require_manager(staff: Staff) -> StaffPrincipal:
    """店長以上: admin cookie, or a POS owner/manager token; other staff get 403.

    For actions that move money or erase records outside the till flow
    (stored-value top-up, deleting / editing members, discount rules, stock
    adjustments). Till-flow sensitive actions (退菜/折扣) keep their inline
    manager-PIN override via ``authorize_sensitive`` instead.
    """
    if isinstance(staff, PosPrincipal) and staff.role not in _MANAGER_ROLES:
        raise AuthorizationError("需要店長權限")
    return staff


MANAGER_ONLY = [Depends(require_manager)]


def staff_from_websocket(websocket: WebSocket) -> StaffPrincipal | None:
    """Auth for WebSocket upgrades (browsers can't set ``Authorization`` on WS).

    Accepts the admin cookie (sent automatically, same-origin) or a POS token
    in the ``token`` query param. Returns ``None`` when neither is valid; the
    endpoint then closes the socket with 4401 (policy: no live data unauth'd).
    """
    settings = get_settings()
    cookie = websocket.cookies.get(COOKIE_NAME)
    if cookie and verify_session_token(cookie, settings):
        return AdminPrincipal()
    token = websocket.query_params.get("token")
    if token:
        return verify_pos_token(token, settings)
    return None


def require_store_access(staff: StaffPrincipal, store_id: uuid.UUID) -> None:
    """POS staff may only act on their own store (403); admin is unrestricted.

    Use for *create*-style calls where the caller names the store. For reads
    and mutations on an existing row, prefer reporting a foreign-store row as
    404 so existence isn't leaked (see ``orders_service.ensure_order_access``).
    """
    if isinstance(staff, PosPrincipal) and staff.store_id != store_id:
        raise AuthorizationError("無權操作其他門市的資料")


__all__ = [
    "MANAGER_ONLY",
    "STAFF_ONLY",
    "MaybeStaff",
    "Staff",
    "StaffPrincipal",
    "optional_staff",
    "require_manager",
    "require_staff",
    "require_staff_in_store",
    "require_store_access",
    "staff_from_websocket",
]
