"""LINE ⇄ CRM integration tests.

A. Inbound: a verified ``/line/webhook`` message event from a known customer
   becomes an INBOUND LINE ``CustomerInteraction`` (via the default event
   handler → ``services/crm_line_bridge``).
B. Outbound: ``POST /crm/tags/{tag_id}/broadcast`` LINE-pushes to tagged
   customers and logs one OUTBOUND interaction per customer reached.

Every LINE user id is random per test (the bridge resolves ids system-wide,
so a fixed id could collide with seed/demo rows). All reads are scoped to
the seeded tenant / customers — no whole-table scans.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio  # type: ignore[import-not-found]
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from restaurant_api.api.auth import AdminPrincipal, require_admin
from restaurant_api.api.deps import (
    get_current_tenant_id,
    get_db,
    get_line_channel_secret,
    get_line_messenger,
)
from restaurant_api.integrations.line import (
    BroadcastAudience,
    LineMessage,
    StubLineMessenger,
)
from restaurant_api.main import app
from restaurant_api.models import (
    AuditLog,
    Customer,
    CustomerInteraction,
    CustomerTag,
    CustomerTagLink,
    InteractionChannel,
    InteractionDirection,
    Tenant,
)
from restaurant_api.routers import crm as crm_router
from restaurant_api.services import crm_line_bridge, crm_service

pytestmark = pytest.mark.asyncio

SECRET = "crm-line-test-secret"
TS_MS = 1_763_604_000_123  # 2025-11-20T02:00:00.123Z


def _uid() -> str:
    return f"U{uuid.uuid4().hex}"


def _sign(body: bytes) -> str:
    return base64.b64encode(
        hmac.new(SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("utf-8")


# ──────────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────────


def _wire(db_session: AsyncSession, tenant_id: uuid.UUID) -> None:
    crm_router._mount()

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_tenant_id] = lambda: tenant_id
    app.dependency_overrides[get_line_channel_secret] = lambda: SECRET


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, seed_tenant: Tenant, stub_messenger: StubLineMessenger
) -> AsyncIterator[httpx.AsyncClient]:
    """Admin-authenticated client; real default LINE event handler."""
    _wire(db_session, seed_tenant.id)
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def anon(
    db_session: AsyncSession, seed_tenant: Tenant, stub_messenger: StubLineMessenger
) -> AsyncIterator[httpx.AsyncClient]:
    """Same wiring but the admin gate stays live."""
    _wire(db_session, seed_tenant.id)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _customer(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    line_user_id: str | None = None,
    name: str = "林小姐",
    deleted: bool = False,
) -> Customer:
    c = Customer(tenant_id=tenant_id, display_name=name, line_user_id=line_user_id)
    if deleted:
        c.deleted_at = datetime.now(UTC)
    db.add(c)
    await db.flush()
    return c


async def _tag(
    db: AsyncSession, tenant_id: uuid.UUID, *, name: str = "VIP", deleted: bool = False
) -> CustomerTag:
    t = CustomerTag(tenant_id=tenant_id, name=f"{name}-{uuid.uuid4().hex[:6]}")
    if deleted:
        t.deleted_at = datetime.now(UTC)
    db.add(t)
    await db.flush()
    return t


async def _link(db: AsyncSession, tag: CustomerTag, *customers: Customer) -> None:
    for c in customers:
        db.add(CustomerTagLink(tenant_id=tag.tenant_id, customer_id=c.id, tag_id=tag.id))
    await db.flush()


async def _interactions(db: AsyncSession, *customers: Customer) -> list[CustomerInteraction]:
    rows = (
        await db.execute(
            select(CustomerInteraction)
            .where(CustomerInteraction.customer_id.in_([c.id for c in customers]))
            .order_by(CustomerInteraction.occurred_at)
        )
    ).scalars().all()
    return list(rows)


def _message_event(
    user_id: str | None, message: dict[str, Any], *, event_type: str = "message"
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "type": event_type,
        "replyToken": "R-1",
        "timestamp": TS_MS,
        "source": {"type": "user", "userId": user_id} if user_id else {"type": "user"},
    }
    if event_type == "message":
        ev["message"] = message
    return ev


async def _post_webhook(c: httpx.AsyncClient, *events: dict[str, Any]) -> httpx.Response:
    body = json.dumps({"destination": "Ubot", "events": list(events)}).encode("utf-8")
    return await c.post("/line/webhook", content=body, headers={"X-Line-Signature": _sign(body)})


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "id": "m1", "text": text}


# ──────────────────────────────────────────────────────────────────────────
# A. Inbound LINE message → CustomerInteraction
# ──────────────────────────────────────────────────────────────────────────


async def test_text_message_writes_inbound_interaction(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)

    resp = await _post_webhook(client, _message_event(uid, _text("  明天晚上 7 點 4 位  ")))

    assert resp.status_code == 200
    [row] = await _interactions(db_session, cust)
    assert row.tenant_id == seed_tenant.id
    assert row.channel is InteractionChannel.LINE
    assert row.direction is InteractionDirection.INBOUND
    assert row.summary == "明天晚上 7 點 4 位"
    assert row.occurred_at == datetime(2025, 11, 20, 2, 0, 0, 123000, tzinfo=UTC)


async def test_long_text_truncated_to_500(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)

    await _post_webhook(client, _message_event(uid, _text("好" * 800)))

    [row] = await _interactions(db_session, cust)
    assert row.summary == "好" * 500


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"type": "image", "id": "m2"}, "[圖片]"),
        ({"type": "sticker", "id": "m3"}, "[貼圖]"),
        ({"type": "location", "id": "m4"}, "[位置]"),
        ({"type": "brand_new_kind", "id": "m5"}, "[brand_new_kind]"),
    ],
)
async def test_non_text_message_summary_placeholder(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    message: dict[str, Any],
    expected: str,
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)

    await _post_webhook(client, _message_event(uid, message))

    [row] = await _interactions(db_session, cust)
    assert row.summary == expected


async def test_unknown_line_user_writes_nothing_and_creates_no_customer(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    uid = _uid()
    resp = await _post_webhook(client, _message_event(uid, _text("hi")))

    assert resp.status_code == 200
    n = (
        await db_session.execute(
            select(func.count()).select_from(Customer).where(Customer.line_user_id == uid)
        )
    ).scalar_one()
    assert n == 0


async def test_soft_deleted_customer_not_written(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid, deleted=True)

    resp = await _post_webhook(client, _message_event(uid, _text("hi")))

    assert resp.status_code == 200
    assert await _interactions(db_session, cust) == []


async def test_same_line_user_in_two_tenants_is_ambiguous_and_skipped(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    other = Tenant(name="Other Tenant", slug=f"other-{uuid.uuid4().hex[:8]}")
    db_session.add(other)
    await db_session.flush()
    uid = _uid()
    mine = await _customer(db_session, seed_tenant.id, line_user_id=uid)
    theirs = await _customer(db_session, other.id, line_user_id=uid)

    resp = await _post_webhook(client, _message_event(uid, _text("訂位")))

    assert resp.status_code == 200
    assert await _interactions(db_session, mine, theirs) == []


async def test_non_message_events_not_written(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)
    follow = _message_event(uid, {}, event_type="follow")
    postback = {**_message_event(uid, {}, event_type="postback"), "postback": {"data": "a=1"}}

    resp = await _post_webhook(client, follow, postback)

    assert resp.json() == {"ok": True, "handled": 2}
    assert await _interactions(db_session, cust) == []


async def test_bridge_exception_does_not_500_webhook(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)

    async def _boom(session: AsyncSession, event: Any) -> None:
        raise RuntimeError("db exploded")

    monkeypatch.setattr(crm_line_bridge, "record_inbound_line_event", _boom)

    resp = await _post_webhook(client, _message_event(uid, _text("hi")))

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "handled": 1}
    assert await _interactions(db_session, cust) == []


async def test_failed_event_does_not_block_later_events_in_batch(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_uid, bad_uid = _uid(), _uid()
    good = await _customer(db_session, seed_tenant.id, line_user_id=good_uid, name="好")
    real = crm_line_bridge.record_inbound_line_event

    async def _flaky(session: AsyncSession, event: Any) -> Any:
        if event.source.user_id == bad_uid:
            raise RuntimeError("one bad event")
        return await real(session, event)

    monkeypatch.setattr(crm_line_bridge, "record_inbound_line_event", _flaky)

    resp = await _post_webhook(
        client,
        _message_event(bad_uid, _text("x")),
        _message_event(good_uid, _text("還有位子嗎")),
    )

    assert resp.status_code == 200
    [row] = await _interactions(db_session, good)
    assert row.summary == "還有位子嗎"


async def test_inbound_interaction_is_audited_with_source(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)
    await _post_webhook(client, _message_event(uid, _text("hi")))
    [row] = await _interactions(db_session, cust)

    entry = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == seed_tenant.id, AuditLog.target_id == row.id
            )
        )
    ).scalar_one()
    assert entry.action == "crm.interaction.created"
    assert entry.after is not None
    assert entry.after["source"] == "line_webhook"


async def test_webhook_signature_still_enforced_with_default_handler(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    uid = _uid()
    cust = await _customer(db_session, seed_tenant.id, line_user_id=uid)
    body = json.dumps({"events": [_message_event(uid, _text("forged"))]}).encode()

    resp = await client.post(
        "/line/webhook", content=body, headers={"X-Line-Signature": "deadbeef"}
    )

    assert resp.status_code == 401
    assert await _interactions(db_session, cust) == []


# ──────────────────────────────────────────────────────────────────────────
# B. Tag broadcast
# ──────────────────────────────────────────────────────────────────────────


class _FailingMessenger(StubLineMessenger):
    """Raises on the first ``fail_calls`` broadcasts, then behaves like the stub."""

    def __init__(self, fail_calls: int) -> None:
        super().__init__()
        self.fail_calls = fail_calls

    async def broadcast(self, audience: BroadcastAudience, message: LineMessage) -> int:
        if self.fail_calls > 0:
            self.fail_calls -= 1
            raise RuntimeError("LINE API 500")
        return await super().broadcast(audience, message)


def _recipients(stub: StubLineMessenger) -> list[str]:
    out: list[str] = []
    for entry in stub.sent_messages:
        audience = entry["audience"]
        assert isinstance(audience, BroadcastAudience)
        out.extend(audience.explicit_user_ids)
    return out


async def test_broadcast_pushes_only_to_customers_with_line(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    stub_messenger: StubLineMessenger,
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    u1, u2 = _uid(), _uid()
    a = await _customer(db_session, seed_tenant.id, line_user_id=u1)
    b = await _customer(db_session, seed_tenant.id, line_user_id=u2)
    no_line = await _customer(db_session, seed_tenant.id)
    untagged = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    await _link(db_session, tag, a, b, no_line)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "週末買一送一"})

    assert resp.status_code == 200
    assert sorted(_recipients(stub_messenger)) == sorted([u1, u2])
    assert untagged.line_user_id not in _recipients(stub_messenger)
    message = stub_messenger.sent_messages[0]["message"]
    assert isinstance(message, LineMessage)
    assert message.text == "週末買一送一"


async def test_broadcast_counts_skipped_no_line(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    with_line = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    n1 = await _customer(db_session, seed_tenant.id)
    n2 = await _customer(db_session, seed_tenant.id)
    await _link(db_session, tag, with_line, n1, n2)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.json() == {
        "tag_id": str(tag.id),
        "targeted": 3,
        "sent": 1,
        "failed": 0,
        "skipped_no_line": 2,
    }


async def test_broadcast_excludes_soft_deleted_customers(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    stub_messenger: StubLineMessenger,
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    live = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    gone = await _customer(db_session, seed_tenant.id, line_user_id=_uid(), deleted=True)
    await _link(db_session, tag, live, gone)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.json()["targeted"] == 1
    assert _recipients(stub_messenger) == [live.line_user_id]


async def test_broadcast_writes_one_outbound_interaction_per_sent(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    tag = await _tag(db_session, seed_tenant.id, name="素食")
    a = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    b = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    no_line = await _customer(db_session, seed_tenant.id)
    await _link(db_session, tag, a, b, no_line)
    text = "新菜上市" + "!" * 300

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": text})

    rows = await _interactions(db_session, a, b, no_line)
    assert len(rows) == resp.json()["sent"] == 2
    assert {r.customer_id for r in rows} == {a.id, b.id}
    for r in rows:
        assert r.channel is InteractionChannel.LINE
        assert r.direction is InteractionDirection.OUTBOUND
        assert r.summary == f"[標籤推播:{tag.name}] {text[:200]}"


async def test_broadcast_messenger_failure_counted_as_failed(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    app.dependency_overrides[get_line_messenger] = lambda: _FailingMessenger(fail_calls=99)
    tag = await _tag(db_session, seed_tenant.id)
    a = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    b = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    await _link(db_session, tag, a, b)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.status_code == 200
    body = resp.json()
    assert (body["sent"], body["failed"]) == (0, 2)
    assert await _interactions(db_session, a, b) == []


async def test_broadcast_partial_batch_failure_keeps_going(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(crm_service, "BROADCAST_BATCH_SIZE", 1)
    failing = _FailingMessenger(fail_calls=1)
    app.dependency_overrides[get_line_messenger] = lambda: failing
    tag = await _tag(db_session, seed_tenant.id)
    customers = [await _customer(db_session, seed_tenant.id, line_user_id=_uid()) for _ in range(3)]
    await _link(db_session, tag, *customers)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    body = resp.json()
    assert (body["sent"], body["failed"]) == (2, 1)
    assert len(await _interactions(db_session, *customers)) == 2


async def test_broadcast_unknown_tag_404(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"/crm/tags/{uuid.uuid4()}/broadcast", json={"text": "hi"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "NOT_FOUND"


async def test_broadcast_soft_deleted_tag_404(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    stub_messenger: StubLineMessenger,
) -> None:
    tag = await _tag(db_session, seed_tenant.id, deleted=True)
    c = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    await _link(db_session, tag, c)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.status_code == 404
    assert stub_messenger.sent_messages == []


async def test_broadcast_other_tenant_tag_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    other = Tenant(name="Other", slug=f"other-{uuid.uuid4().hex[:8]}")
    db_session.add(other)
    await db_session.flush()
    tag = await _tag(db_session, other.id)

    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.status_code == 404


async def test_broadcast_requires_admin(
    anon: httpx.AsyncClient,
    db_session: AsyncSession,
    seed_tenant: Tenant,
    stub_messenger: StubLineMessenger,
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    c = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    await _link(db_session, tag, c)

    resp = await anon.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "hi"})

    assert resp.status_code == 401
    assert stub_messenger.sent_messages == []
    assert await _interactions(db_session, c) == []


@pytest.mark.parametrize("text", ["", "   ", "x" * 1001])
async def test_broadcast_text_length_validated(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant, text: str
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    resp = await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": text})
    assert resp.status_code == 422


async def test_broadcast_writes_audit(
    client: httpx.AsyncClient, db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    tag = await _tag(db_session, seed_tenant.id)
    a = await _customer(db_session, seed_tenant.id, line_user_id=_uid())
    n = await _customer(db_session, seed_tenant.id)
    await _link(db_session, tag, a, n)

    await client.post(f"/crm/tags/{tag.id}/broadcast", json={"text": "生日快樂"})

    entry = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == seed_tenant.id,
                AuditLog.target_id == tag.id,
                AuditLog.action == "crm.tag.broadcast",
            )
        )
    ).scalar_one()
    assert entry.after is not None
    assert entry.after["tag_name"] == tag.name
    assert entry.after["text"] == "生日快樂"
    assert (entry.after["targeted"], entry.after["sent"], entry.after["skipped_no_line"]) == (
        2,
        1,
        1,
    )
