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

import uuid
from typing import Annotated

from fastapi import Cookie, Depends, Header

from ..config import get_settings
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


def require_store_access(staff: StaffPrincipal, store_id: uuid.UUID) -> None:
    """POS staff may only act on their own store (403); admin is unrestricted.

    Use for *create*-style calls where the caller names the store. For reads
    and mutations on an existing row, prefer reporting a foreign-store row as
    404 so existence isn't leaked (see ``orders_service.ensure_order_access``).
    """
    if isinstance(staff, PosPrincipal) and staff.store_id != store_id:
        raise AuthorizationError("無權操作其他門市的資料")


__all__ = [
    "Staff",
    "StaffPrincipal",
    "require_staff",
    "require_store_access",
]
