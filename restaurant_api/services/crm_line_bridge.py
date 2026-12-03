"""LINE inbound message → CRM ``CustomerInteraction`` (聯絡紀錄自動入檔).

Called by the default ``/line/webhook`` event handler for every verified
event. Only ``message`` events are recorded; follows, postbacks, unfollows
etc. are left to their own (future) flows.

Tenant resolution
-----------------
There is no per-tenant LINE channel mapping yet: the webhook verifies one
global ``LINE_CHANNEL_SECRET`` and nothing maps the payload ``destination``
(bot id) to a tenant. ``customers.line_user_id`` is only unique *per
tenant* (``uq_customers_line``), so the same LINE user can be a member of
several tenants. We therefore write **only when the LINE user id resolves
to exactly one live customer system-wide**. Zero matches → not a known
customer (we never auto-create one); two or more → ambiguous, skip with a
warning rather than risk filing the message under the wrong restaurant.
When per-tenant channels land, pass the resolved tenant and scope the
lookup instead. TODO(line_multi_channel)

Failure isolation
-----------------
``record_inbound_line_event_safe`` wraps each write in a SAVEPOINT and
swallows any exception (logged at ERROR): LINE retries a webhook that
doesn't return 2xx, so one bad event must neither 500 the request nor
poison the request transaction for the other events in the batch.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Customer, CustomerInteraction, InteractionChannel, InteractionDirection
from ..schemas.line import LineWebhookEvent
from . import crm_service

logger = logging.getLogger("restaurant_api.services.crm_line_bridge")

SUMMARY_MAX_LEN = 500

# Placeholders for non-text message kinds (LINE message ``type`` values).
_NON_TEXT_SUMMARY: dict[str, str] = {
    "image": "[圖片]",
    "sticker": "[貼圖]",
    "video": "[影片]",
    "audio": "[語音]",
    "file": "[檔案]",
    "location": "[位置]",
}
_EMPTY_TEXT_SUMMARY = "[空白訊息]"


def summarize_message(event: LineWebhookEvent) -> str:
    """Timeline summary: text (≤500 chars) or a ``[類型]`` placeholder."""
    msg = event.message
    if msg is None:
        return "[訊息]"
    if msg.type == "text":
        text = (msg.text or "").strip()
        return text[:SUMMARY_MAX_LEN] if text else _EMPTY_TEXT_SUMMARY
    return _NON_TEXT_SUMMARY.get(msg.type, f"[{msg.type}]")


def event_time(event: LineWebhookEvent) -> datetime:
    """LINE epoch-milliseconds → tz-aware UTC (integer math, no float)."""
    ts = event.timestamp
    if ts is None:
        return datetime.now(UTC)
    seconds, millis = divmod(ts, 1000)
    return datetime.fromtimestamp(seconds, UTC) + timedelta(milliseconds=millis)


async def _resolve_customer(session: AsyncSession, line_user_id: str) -> Customer | None:
    """The single live customer with this LINE id, else None (see module doc)."""
    matches = (
        await session.execute(
            select(Customer)
            .where(
                Customer.line_user_id == line_user_id,
                Customer.deleted_at.is_(None),
            )
            .limit(2)
        )
    ).scalars().all()
    if len(matches) > 1:
        # Raw LINE user id is PII — log presence/count only.
        logger.warning(
            "crm.line_bridge.ambiguous_customer",
            extra={"match_count_at_least": len(matches)},
        )
        return None
    return matches[0] if matches else None


async def record_inbound_line_event(
    session: AsyncSession, event: LineWebhookEvent
) -> CustomerInteraction | None:
    """Record a LINE ``message`` event as an INBOUND interaction.

    Returns the new row, or None when the event is not a message, has no
    user id, or doesn't resolve to exactly one live customer.
    """
    if event.type != "message" or event.message is None:
        return None
    line_user_id = event.source.user_id if event.source else None
    if not line_user_id:
        return None
    customer = await _resolve_customer(session, line_user_id)
    if customer is None:
        return None

    row = await crm_service.record_interaction(
        session,
        tenant_id=customer.tenant_id,
        customer_id=customer.id,
        channel=InteractionChannel.LINE,
        direction=InteractionDirection.INBOUND,
        summary=summarize_message(event),
        occurred_at=event_time(event),
        source="line_webhook",
    )
    logger.info(
        "crm.line_bridge.recorded interaction_id=%s customer_id=%s message_type=%s",
        row.id,
        customer.id,
        event.message.type,
    )
    return row


async def record_inbound_line_event_safe(
    session: AsyncSession, event: LineWebhookEvent
) -> CustomerInteraction | None:
    """``record_inbound_line_event`` in a SAVEPOINT; never raises."""
    try:
        async with session.begin_nested():
            return await record_inbound_line_event(session, event)
    except Exception:
        logger.exception(
            "crm.line_bridge.failed",
            extra={"line_event_type": event.type},
        )
        return None


__all__ = [
    "SUMMARY_MAX_LEN",
    "event_time",
    "record_inbound_line_event",
    "record_inbound_line_event_safe",
    "summarize_message",
]
