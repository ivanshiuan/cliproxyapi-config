"""Nightly CRM follow-up: VIP who stopped coming → auto-create a follow-up task.

Target customers (live, per tenant):
  * ``tier`` in (GOLD, PLATINUM), **or**
  * carrying a live tag named "VIP" (case-insensitive),
and ``last_visit_at < now - dormant_days`` (NULL = never visited = not churn).

Idempotency: a customer that already has an OPEN, live task whose title starts
with ``[自動] 久未到店回訪`` is skipped, so re-runs never pile up duplicates.
Once staff mark it DONE/CANCELLED a new one may be created on a later run.

Tasks are created through ``crm_service.create_task`` so the audit row
(``crm.task.created``, actor NULL = system) is identical to a manual task.

Commit ownership: ``run_dormant_vip_followups`` only flushes (caller owns the
transaction); ``run_crm_followup`` is the scheduler entry that owns a session
and commits.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_sessionmaker
from ..models import (
    Customer,
    CustomerTag,
    CustomerTagLink,
    CustomerTask,
    CustomerTaskStatus,
    CustomerTier,
)
from ..schemas.crm import TaskCreateRequest
from ..services import crm_service

logger = logging.getLogger("restaurant_api.jobs.crm_followup")

TPE = ZoneInfo("Asia/Taipei")
TITLE_PREFIX = "[自動] 久未到店回訪"
VIP_TAG_NAME = "vip"
_TITLE_MAX = 200


def _title_for(display_name: str) -> str:
    return f"{TITLE_PREFIX}\uff1a{display_name}"[:_TITLE_MAX]


async def run_dormant_vip_followups(
    session: AsyncSession,
    *,
    now: datetime,
    dormant_days: int = 30,
    due_in_days: int = 3,
    tenant_id: uuid.UUID | None = None,
) -> int:
    """Create follow-up tasks for dormant VIPs. Returns the number created.

    ``tenant_id`` optionally restricts the sweep to one tenant (the nightly
    entry point leaves it None = every tenant, each task using its own
    customer's tenant). Flushes only; never commits.
    """
    cutoff = now - timedelta(days=dormant_days)

    vip_tagged = exists(
        select(CustomerTagLink.id)
        .join(CustomerTag, CustomerTag.id == CustomerTagLink.tag_id)
        .where(
            CustomerTagLink.customer_id == Customer.id,
            CustomerTag.tenant_id == Customer.tenant_id,
            CustomerTag.deleted_at.is_(None),
            func.lower(CustomerTag.name) == VIP_TAG_NAME,
        )
    )
    has_open_auto = exists(
        select(CustomerTask.id).where(
            CustomerTask.customer_id == Customer.id,
            CustomerTask.tenant_id == Customer.tenant_id,
            CustomerTask.deleted_at.is_(None),
            CustomerTask.status == CustomerTaskStatus.OPEN,
            CustomerTask.title.startswith(TITLE_PREFIX, autoescape=True),
        )
    )
    stmt = (
        select(Customer)
        .where(
            Customer.deleted_at.is_(None),
            Customer.last_visit_at.is_not(None),
            Customer.last_visit_at < cutoff,
            or_(
                Customer.tier.in_([CustomerTier.GOLD, CustomerTier.PLATINUM]),
                vip_tagged,
            ),
            ~has_open_auto,
        )
        .order_by(Customer.tenant_id, Customer.id)
    )
    if tenant_id is not None:
        stmt = stmt.where(Customer.tenant_id == tenant_id)

    customers = (await session.execute(stmt)).scalars().all()

    created = 0
    for c in customers:
        assert c.last_visit_at is not None  # filtered above
        days = (now - c.last_visit_at).days
        last_tpe = c.last_visit_at.astimezone(TPE).date().isoformat()
        await crm_service.create_task(
            session,
            c.id,
            TaskCreateRequest(
                title=_title_for(c.display_name),
                body=f"已 {days} 天未到店\uff0c最後到店 {last_tpe}\uff08台北時間\uff09",
                due_at=now + timedelta(days=due_in_days),
            ),
            tenant_id=c.tenant_id,
        )
        created += 1

    logger.info(
        "crm.followup.dormant_vip",
        extra={
            "created": created,
            "candidates": len(customers),
            "dormant_days": dormant_days,
            "due_in_days": due_in_days,
        },
    )
    return created


async def run_crm_followup() -> int:
    """Scheduler entry: own a session, run the sweep, commit."""
    SessionLocal = get_sessionmaker()
    async with SessionLocal() as session:
        n = await run_dormant_vip_followups(session, now=datetime.now(UTC))
        await session.commit()
    return n


__all__ = ["TITLE_PREFIX", "run_crm_followup", "run_dormant_vip_followups"]
