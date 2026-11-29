from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import monthly_cash_plan_service
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import resolve_workspace_id


def _serialize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value.quantize(Decimal("0.01")))
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize(item) for item in value]
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    return value


@tool(name="get_monthly_cash_plan", description=(
    "Calculate how much cash remains after income, cards by effective due date, "
    "future installments and recurring bills. Use FIRST for monthly cash-left questions. "
    "Returns exact totals, dated events, deduplication evidence and limitations. "
    "Read-only; no forecast entries are written. Monetary values are decimal strings in workspace currency."),
    parameters={"type": "object", "properties": {"month": {"type": "string", "description": "YYYY-MM"}},
                "required": ["month"], "additionalProperties": False}, tags=["read", "forecast", "reports"])
async def get_monthly_cash_plan(*, session: AsyncSession, ctx: CallContext, month: str) -> dict[str, Any]:
    workspace_id = await resolve_workspace_id(session, ctx)
    try:
        result = await monthly_cash_plan_service.get_monthly_cash_plan(session, workspace_id, month)
    except ValueError as exc:
        raise ToolInputError(str(exc)) from exc
    return _serialize(result)
