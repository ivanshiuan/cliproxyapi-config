"""Tests for the dormant-VIP CRM follow-up job (scoped to seed_tenant)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from restaurant_api.jobs.crm_followup import TITLE_PREFIX, run_dormant_vip_followups
from restaurant_api.models import (
    AuditLog,
    Customer,
    CustomerTag,
    CustomerTagLink,
    CustomerTask,
    CustomerTaskStatus,
    CustomerTier,
    Tenant,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 28, 4, 30, tzinfo=UTC)
OLD = NOW - timedelta(days=45)


async def _cust(
    db: AsyncSession,
    tenant: Tenant,
    *,
    tier: CustomerTier = CustomerTier.GOLD,
    last_visit: datetime | None = OLD,
    name: str = "王大明",
    deleted: bool = False,
) -> Customer:
    c = Customer(
        tenant_id=tenant.id,
        display_name=name,
        tier=tier,
        last_visit_at=last_visit,
        deleted_at=NOW if deleted else None,
    )
    db.add(c)
    await db.flush()
    return c


async def _tag(
    db: AsyncSession,
    tenant: Tenant,
    customer: Customer,
    name: str = "VIP",
    *,
    deleted: bool = False,
) -> None:
    tag = CustomerTag(tenant_id=tenant.id, name=name, deleted_at=NOW if deleted else None)
    db.add(tag)
    await db.flush()
    db.add(CustomerTagLink(tenant_id=tenant.id, customer_id=customer.id, tag_id=tag.id))
    await db.flush()


async def _run(db: AsyncSession, tenant: Tenant) -> int:
    return await run_dormant_vip_followups(db, now=NOW, tenant_id=tenant.id)


async def _tasks(db: AsyncSession, tenant: Tenant) -> list[CustomerTask]:
    return list(
        (
            await db.execute(
                select(CustomerTask).where(CustomerTask.tenant_id == tenant.id)
            )
        ).scalars()
    )


async def test_gold_dormant_creates_task(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    c = await _cust(db_session, seed_tenant, tier=CustomerTier.GOLD)
    assert await _run(db_session, seed_tenant) == 1
    (t,) = await _tasks(db_session, seed_tenant)
    assert t.customer_id == c.id
    assert t.title == f"{TITLE_PREFIX}\uff1a王大明"
    assert t.status is CustomerTaskStatus.OPEN
    assert t.assignee_employee_id is None
    assert t.created_by_employee_id is None
    assert t.body is not None and "已 45 天未到店" in t.body
    assert "2026-10-14" in t.body  # 11/28 - 45d, Taipei date


async def test_platinum_dormant_creates_task(
    db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _cust(db_session, seed_tenant, tier=CustomerTier.PLATINUM)
    assert await _run(db_session, seed_tenant) == 1


async def test_regular_without_tag_skipped(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant, tier=CustomerTier.REGULAR)
    assert await _run(db_session, seed_tenant) == 0
    assert await _tasks(db_session, seed_tenant) == []


async def test_regular_with_vip_tag_creates(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    c = await _cust(db_session, seed_tenant, tier=CustomerTier.REGULAR)
    await _tag(db_session, seed_tenant, c, "VIP")
    assert await _run(db_session, seed_tenant) == 1


async def test_lowercase_vip_tag_counts(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    c = await _cust(db_session, seed_tenant, tier=CustomerTier.SILVER)
    await _tag(db_session, seed_tenant, c, "vip")
    assert await _run(db_session, seed_tenant) == 1


async def test_soft_deleted_vip_tag_ignored(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    c = await _cust(db_session, seed_tenant, tier=CustomerTier.REGULAR)
    await _tag(db_session, seed_tenant, c, "VIP", deleted=True)
    assert await _run(db_session, seed_tenant) == 0


async def test_recent_visit_skipped(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant, last_visit=NOW - timedelta(days=10))
    assert await _run(db_session, seed_tenant) == 0


async def test_null_last_visit_skipped(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant, last_visit=None)
    assert await _run(db_session, seed_tenant) == 0


async def test_rerun_is_idempotent(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant)
    assert await _run(db_session, seed_tenant) == 1
    assert await _run(db_session, seed_tenant) == 0
    assert len(await _tasks(db_session, seed_tenant)) == 1


async def test_done_task_does_not_block_new_one(
    db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _cust(db_session, seed_tenant)
    assert await _run(db_session, seed_tenant) == 1
    (t,) = await _tasks(db_session, seed_tenant)
    t.status = CustomerTaskStatus.DONE
    await db_session.flush()
    assert await _run(db_session, seed_tenant) == 1
    assert len(await _tasks(db_session, seed_tenant)) == 2


async def test_soft_deleted_customer_skipped(
    db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _cust(db_session, seed_tenant, deleted=True)
    assert await _run(db_session, seed_tenant) == 0


async def test_due_at_is_now_plus_three_days(
    db_session: AsyncSession, seed_tenant: Tenant
) -> None:
    await _cust(db_session, seed_tenant)
    await _run(db_session, seed_tenant)
    (t,) = await _tasks(db_session, seed_tenant)
    assert t.due_at == NOW + timedelta(days=3)


async def test_audit_row_written(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant)
    await _run(db_session, seed_tenant)
    (t,) = await _tasks(db_session, seed_tenant)
    rows = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == seed_tenant.id,
                AuditLog.action == "crm.task.created",
                AuditLog.target_id == t.id,
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].actor_id is None


async def test_return_counts_multiple(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant, name="A", tier=CustomerTier.GOLD)
    await _cust(db_session, seed_tenant, name="B", tier=CustomerTier.PLATINUM)
    await _cust(db_session, seed_tenant, name="C", tier=CustomerTier.REGULAR)
    assert await _run(db_session, seed_tenant) == 2


async def test_long_name_title_capped(db_session: AsyncSession, seed_tenant: Tenant) -> None:
    await _cust(db_session, seed_tenant, name="名" * 80)
    await _run(db_session, seed_tenant)
    (t,) = await _tasks(db_session, seed_tenant)
    assert len(t.title) <= 200
