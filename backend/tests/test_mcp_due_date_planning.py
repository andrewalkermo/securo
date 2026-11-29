"""The agent must see the same bill dates as the transaction list."""
import uuid
from datetime import date
from decimal import Decimal

import pytest

import mcp_server.tools  # noqa: F401
from app.models.category import Category
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY


@pytest.fixture
def ctx(test_user, test_workspace):
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id)


async def seed(session, test_user, test_workspace, test_account, **changes):
    fields = dict(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Installment purchase", amount=Decimal("10"),
        amount_primary=Decimal("50"), currency="USD", type="debit", status="posted",
        date=date(2026, 11, 10), effective_date=date(2026, 12, 7), source="manual",
    )
    fields.update(changes)
    tx = Transaction(**fields)
    session.add(tx)
    await session.commit()
    return tx


@pytest.mark.parametrize("group_by,expected", [("account", None), ("day", "2026-12-07"), ("month", "2026-12")])
async def test_aggregate_effective_period_and_buckets(session, ctx, test_user, test_workspace, test_account, group_by, expected):
    await seed(session, test_user, test_workspace, test_account)
    aggregate = REGISTRY["aggregate"].handler
    args = dict(session=session, ctx=ctx, group_by=group_by, from_date="2026-12-01", to_date="2026-12-31")
    assert (await aggregate(**args))["items"] == []
    result = await aggregate(**args, accounting_mode="accrual")
    assert result["date_basis"] == "reporting_date"
    assert result["items"][0]["value"] == 50
    assert result["items"][0]["count"] == 1
    assert result["items"][0]["bucket"] == (expected or str(test_account.id))


async def test_bill_and_reporting_overrides_win(session, ctx, test_user, test_workspace, test_account):
    await seed(session, test_user, test_workspace, test_account, effective_bill_date=date(2027, 1, 9))
    await seed(session, test_user, test_workspace, test_account, effective_bill_date=date(2027, 1, 9), reporting_date_override=date(2027, 2, 9))
    result = await REGISTRY["aggregate"].handler(session=session, ctx=ctx, accounting_mode="accrual", group_by="month")
    assert {r["bucket"]: r["value"] for r in result["items"]} == {"2027-01": 50, "2027-02": 50}


async def test_planning_excludes_ignored_and_opening(session, ctx, test_user, test_workspace, test_account):
    await seed(session, test_user, test_workspace, test_account, installment_number=3, total_installments=6)
    await seed(session, test_user, test_workspace, test_account, is_ignored=True)
    await seed(session, test_user, test_workspace, test_account, source="opening_balance")
    category = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Ignored", is_ignored=True)
    session.add(category)
    await session.commit()
    await seed(session, test_user, test_workspace, test_account, category_id=category.id)
    result = await REGISTRY["aggregate"].handler(session=session, ctx=ctx, accounting_mode="accrual", group_by="account")
    assert result["items"][0]["value"] == 50
    assert result["items"][0]["count"] == 1
    result = await REGISTRY["list_transactions"].handler(session=session, ctx=ctx, accounting_mode="accrual", exclude_ignored=True, exclude_opening_balance=True)
    assert result["total"] == 1
    assert result["items"][0]["installment_number"] == 3
    assert result["items"][0]["total_installments"] == 6
