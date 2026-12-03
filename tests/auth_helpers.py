"""Test helper: treat a test client as a logged-in staff member.

Most router tests exercise business logic, not the login gate, so their
client fixtures call :func:`grant_staff_login` right after overriding
``get_db``. The real 401 gate is covered in ``tests/routers/test_auth_gates.py``
(``anon_client``).
"""

from __future__ import annotations

from restaurant_api.api.auth import AdminPrincipal, require_admin
from restaurant_api.api.staff_auth import optional_staff, require_staff
from restaurant_api.main import app


def grant_staff_login(*, staff: bool = True, admin: bool = True) -> None:
    if staff:
        app.dependency_overrides[require_staff] = lambda: AdminPrincipal()
        app.dependency_overrides[optional_staff] = lambda: AdminPrincipal()
    if admin:
        app.dependency_overrides[require_admin] = lambda: AdminPrincipal()


__all__ = ["grant_staff_login"]
