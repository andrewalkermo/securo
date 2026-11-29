"""Read-only cash commitments, using ledger dates and auditable virtual events.

This is a commitment plan, not a prediction of unrecorded discretionary spending.
No inferred installment or recurring occurrence is written to the ledger.
"""
from __future__ import annotations

import calendar
import re
import unicodedata
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.app_clock import app_today, use_timezone
from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services import account_service
from app.services._query_filters import reporting_date_value
from app.services.credit_card_service import compute_effective_date
from app.services.recurring_transaction_service import get_occurrences_in_range

ZERO = Decimal("0.00")
LIQUID = {"checking", "savings", "wallet"}


def shift_month(day: date, count: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + count, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def merchant_key(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"^\d+\s*-\s*", "", text)
    text = re.sub(r"\([^)]*\)", " ", text)
    text = text.split(" - ", 1)[0]
    text = re.sub(r"\b\d+\s*/\s*\d+\b", " ", text)
    text = re.sub(r"\b(parcelas?|parcela|br|bra|e)\b", " ", text)
    return re.sub(r"[^a-z0-9]", "", text)


def _merchant_match(left: str, right: str) -> bool:
    left, right = merchant_key(left), merchant_key(right)
    return bool(min(len(left), len(right)) >= 4 and (left in right or right in left))


def _valid(tx: Transaction) -> bool:
    # A whole card purchase is cash owed even when its category is excluded
    # from P&L. Explicit ignored rows/categories and transfers are different.
    return not (tx.is_ignored or tx.source == "opening_balance" or tx.transfer_pair_id
                or (tx.category and (tx.category.is_ignored or tx.category.treat_as_transfer)))


def _due(tx: Transaction) -> date:
    return reporting_date_value(tx, "accrual") or tx.date


def _series_key(tx: Transaction) -> tuple | None:
    # Providers can change the description's 3/12 suffix and card-mask presence
    # across imports. Neither is the identity of a purchase. An explicit manual
    # series is stronger than the provider fingerprint.
    if tx.installment_series_id:
        return tx.account_id, "series", str(tx.installment_series_id)
    if tx.installment_purchase_date:
        return tx.account_id, "purchase", tx.installment_purchase_date, merchant_key(tx.description)
    return None


def build_cash_plan(*, today: date, month: str, currency: str, accounts: list[Account],
                    balances: list[dict], transactions: list[Transaction],
                    recurring: list[RecurringTransaction]) -> dict[str, Any]:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("month must be YYYY-MM")
    start = date.fromisoformat(month + "-01")
    end = shift_month(start, 1) - timedelta(days=1)
    if end < today or start > shift_month(today, 12):
        raise ValueError("Choose the current month or a future month within 12 months")
    by_id = {a.id: a for a in accounts}
    warnings: set[str] = set()
    events: list[dict] = []
    coverage: list[dict] = []

    def amount(row) -> Decimal | None:
        if row.amount_primary is not None:
            return abs(Decimal(str(row.amount_primary)))
        if row.currency == currency:
            return abs(Decimal(str(row.amount)))
        warnings.add("Missing currency conversion: " + row.description)
        return None

    def emit(aid, day, value, kind, description, origin, **extra):
        if today <= day <= end:
            events.append(dict(account_id=str(aid) if aid else None, date=day, amount=value,
                               kind=kind, description=description, origin=origin, **extra))

    cash = ZERO
    cash_accounts = []
    for row in balances:
        if row["type"] not in LIQUID:
            continue
        value = row.get("balance_primary")
        if value is None and row["currency"] == currency:
            value = row["current_balance"]
        if value is None:
            warnings.add("Missing balance conversion: " + row["name"])
            continue
        cash += Decimal(str(value))
        cash_accounts.append(dict(account=row.get("display_name") or row["name"], amount=Decimal(str(value))))

    financial = [t for t in transactions if t.account_id in by_id and _valid(t)]
    suppressed_duplicates = []
    suppressed_ids = set()
    # A bank charge supersedes a generated placeholder, even when sync did not
    # attach it to the rule. Never suppress one bank row on another bank row.
    for tx in financial:
        if tx.source != "recurring":
            continue
        candidates = [other for other in financial if other.source in {"sync", "import"}
                      and other.account_id == tx.account_id and other.type == tx.type
                      and (_due(other).year, _due(other).month) == (_due(tx).year, _due(tx).month)
                      and _merchant_match(other.description, tx.description)
                      and (other_value := amount(other)) is not None and (placeholder_value := amount(tx)) is not None
                      and abs(other_value - placeholder_value) <= max(Decimal("0.10"), placeholder_value * Decimal("0.05"))]
        if len(candidates) == 1:
            suppressed_ids.add(tx.id)
            suppressed_duplicates.append(dict(placeholder_id=str(tx.id), bank_transaction_id=str(candidates[0].id),
                                              description=tx.description))
    financial = [tx for tx in financial if tx.id not in suppressed_ids]
    for tx in financial:
        account = by_id[tx.account_id]
        value = amount(tx)
        if value is None:
            continue
        if account.type == "credit_card":
            # Synced purchases default to is_paid=True, including a future bill.
            # That flag is NOT evidence that its statement has been paid.
            emit(tx.account_id, _due(tx), value if tx.type == "debit" else -value,
                 "card", tx.description, "stored", transaction_id=str(tx.id),
                 purchase_date=tx.date, status=tx.status)
        elif account.type in LIQUID and (tx.date > today or tx.status == "pending"):
            # Today's settled cash is already in the starting balance. Reporting
            # overrides do not move that cash for a second time.
            emit(tx.account_id, max(today, tx.date), value, "income" if tx.type == "credit" else "bill",
                 tx.description, "stored", transaction_id=str(tx.id), status=tx.status)

    groups: dict[tuple, list[Transaction]] = defaultdict(list)
    for tx in transactions:
        if tx.account_id not in by_id or by_id[tx.account_id].type != "credit_card" or not tx.installment_number:
            continue
        key = _series_key(tx)
        if key:
            groups[key].append(tx)
        elif tx.total_installments and tx.total_installments > tx.installment_number and _due(tx) >= today - timedelta(days=62):
            warnings.add("Cannot project an installment without a purchase/series anchor: " + tx.description)
    # Some bank feeds replace purchase_date with each statement's posting date.
    # Join those fingerprints only when merchant, amount and inferred first
    # billing month agree. Existing manual series retain their explicit identity.
    merged: list[list[Transaction]] = []
    for rows in groups.values():
        compatible = []
        for i, previous in enumerate(merged):
            if any(a.installment_series_id or b.installment_series_id for a in rows for b in previous):
                continue
            if any(a.account_id == b.account_id and merchant_key(a.description) == merchant_key(b.description)
                   and a.total_installments == b.total_installments
                   and abs(abs(a.amount) - abs(b.amount)) <= Decimal("0.10")
                   and shift_month(_due(a), 1 - (a.installment_number or 1)).strftime("%Y-%m")
                   == shift_month(_due(b), 1 - (b.installment_number or 1)).strftime("%Y-%m")
                   for a in rows for b in previous):
                compatible.append(i)
        for i in reversed(compatible):
            rows = rows + merged.pop(i)
        merged.append(rows)
    for rows in merged:
        # Existing later rows always win, even if ignored, paid or rescheduled.
        # This prevents reintroducing a cancelled or manually moved installment.
        total = max(t.total_installments or 1 for t in rows)
        if total <= 1:
            continue
        anchor = max(rows, key=lambda t: (t.installment_number or 0, t.date))
        if not _valid(anchor) or anchor.type != "debit":
            continue
        value = amount(anchor)
        if value is None:
            continue
        observed = {t.installment_number for t in rows}
        for number in range((anchor.installment_number or 1) + 1, total + 1):
            if number in observed:
                continue
            day = shift_month(_due(anchor), number - (anchor.installment_number or 1))
            # Never infer historical missing installments as an overdue bill.
            if day < today:
                continue
            # A manual series can cover the same bank purchase without sharing
            # its series id. Match a same-number, same-purchase-date sibling.
            duplicate = any(t.account_id == anchor.account_id and t.installment_number == number
                            and t.installment_purchase_date == anchor.installment_purchase_date
                            and _merchant_match(t.description, anchor.description)
                            for t in transactions)
            # A generated recurring placeholder can already represent this
            # installment without carrying installment metadata at all.
            duplicate = duplicate or any(t.account_id == anchor.account_id and t.installment_number is None
                            and (_due(t).year, _due(t).month) == (day.year, day.month)
                            and _merchant_match(t.description, anchor.description)
                            and (existing_value := amount(t)) is not None and abs(existing_value - value) <= Decimal("0.10")
                            for t in financial)
            if not duplicate:
                emit(anchor.account_id, day, value, "card", anchor.description, "installment_forecast",
                     installment_number=number, total_installments=total,
                     anchor_transaction_id=str(anchor.id))

    used_transactions: set[uuid.UUID] = set()
    used_virtual: set[int] = set()
    for rule in recurring:
        if not rule.is_active or (rule.category and (rule.category.is_ignored or rule.category.treat_as_transfer)):
            continue
        account = by_id.get(rule.account_id)
        if rule.account_id and not account:
            continue
        is_card = bool(account and account.type == "credit_card")
        value = amount(rule)
        if value is None:
            continue
        if is_card and not (account.statement_close_day and account.payment_due_day):
            warnings.add("Missing card cycle: " + rule.description)
            continue
        # Include the previous purchase cycle: an occurrence before today can
        # still debit a future card bill. Honor start/end and weekend rules.
        occurrences = get_occurrences_in_range(rule.start_date, rule.frequency, rule.end_date,
                           today - timedelta(days=65) if is_card else today,
                           end + timedelta(days=1), intended_day=rule.day_of_month or rule.start_date.day,
                           weekend_adjustment=rule.weekend_adjustment or "none")
        for occurrence in occurrences:
            day = compute_effective_date(occurrence, account.statement_close_day, account.payment_due_day) if is_card else occurrence
            if not today <= day <= end:
                continue
            ignored_occurrence = [tx for tx in transactions if tx.recurring_transaction_id == rule.id
                                  and not _valid(tx) and abs((tx.date - occurrence).days) <= 5
                                  and (_due(tx).year, _due(tx).month) == (day.year, day.month)]
            if ignored_occurrence:
                coverage.append(dict(recurrence=rule.description, occurrence=occurrence,
                                     covered_by=str(ignored_occurrence[0].id), basis="explicitly_ignored_occurrence"))
                continue
            candidates = []
            for tx in financial:
                if tx.id in used_transactions or tx.account_id != rule.account_id or tx.type != rule.type:
                    continue
                same_period = ((_due(tx).year, _due(tx).month) == (day.year, day.month) if is_card
                               else abs((tx.date - occurrence).days) <= 5)
                if not same_period:
                    continue
                linked = tx.recurring_transaction_id == rule.id
                actual = amount(tx)
                near = actual is not None and abs(actual - value) <= max(Decimal("0.10"), value * Decimal("0.05"))
                merchant = _merchant_match(tx.description, rule.description)
                category = rule.category_id and tx.category_id == rule.category_id
                if linked or (near and (merchant or category)):
                    candidates.append((not linked, not merchant, tx))
            candidates.sort(key=lambda c: c[:2])
            if candidates and (len(candidates) == 1 or candidates[0][:2] < candidates[1][:2]):
                tx = candidates[0][2]
                used_transactions.add(tx.id)
                coverage.append(dict(recurrence=rule.description, occurrence=occurrence,
                                     covered_by=str(tx.id), basis="linked" if not candidates[0][0] else "unique_match"))
                continue
            virtual = [(i, e) for i, e in enumerate(events) if i not in used_virtual
                       and e["origin"] == "installment_forecast" and e["account_id"] == str(rule.account_id)
                       and (e["date"].year, e["date"].month) == (day.year, day.month)
                       and abs(e["amount"] - value) <= Decimal("0.10")
                       and _merchant_match(e["description"], rule.description)]
            if len(virtual) == 1:
                used_virtual.add(virtual[0][0])
                coverage.append(dict(recurrence=rule.description, occurrence=occurrence, covered_by="installment_forecast"))
                continue
            if candidates:
                warnings.add("Ambiguous recurring coverage; included conservatively: " + rule.description)
            emit(rule.account_id, day, value if rule.type == "debit" or not is_card else -value,
                 "card" if is_card else ("income" if rule.type == "credit" else "bill"), rule.description,
                 "recurring_forecast", occurrence_date=occurrence, recurrence_id=str(rule.id), frequency=rule.frequency)

    events.sort(key=lambda e: (e["date"], e["kind"], e["description"]))
    def signed(event):
        return event["amount"] if event["kind"] == "income" else -event["amount"]
    bridge = sum((signed(e) for e in events if e["date"] < start), ZERO)
    monthly = [e for e in events if e["date"] >= start]
    totals = {k: sum((e["amount"] for e in monthly if e["kind"] == k), ZERO) for k in ("income", "bill", "card")}
    net = totals["income"] - totals["bill"] - totals["card"]
    annual_income = sum((e["amount"] for e in monthly if e["kind"] == "income" and e.get("frequency") == "yearly"), ZERO)
    running = minimum = cash
    minimum_day = today
    for day in sorted({e["date"] for e in events}):
        running += sum((signed(e) for e in events if e["date"] == day), ZERO)
        if running < minimum:
            minimum, minimum_day = running, day
    card_rows: dict[tuple, dict] = {}
    for event in monthly:
        if event["kind"] != "card":
            continue
        key = event["account_id"], event["date"]
        row = card_rows.setdefault(key, dict(account_id=key[0], date=key[1], stored=ZERO, forecast=ZERO, total=ZERO))
        row["stored" if event["origin"] == "stored" else "forecast"] += event["amount"]
        row["total"] += event["amount"]
    names = {str(a.id): a.display_name or a.name for a in accounts}
    cards = [{**r, "account": names[r["account_id"]]} for r in card_rows.values()]
    cards.sort(key=lambda r: (r["date"], r["account"]))
    return dict(month=month, as_of=today, currency=currency, cash_today=cash, cash_accounts=cash_accounts,
                bridge_net_until_month=bridge, projected_cash_at_month_start=cash + bridge,
                income=totals["income"], direct_bills=totals["bill"], card_bills=totals["card"],
                month_income_less_commitments=net, projected_cash_after_commitments=cash + bridge + net,
                annual_income_forecast=annual_income,
                month_net_without_annual_income=net - annual_income,
                minimum_projected_cash=minimum, minimum_date=minimum_day, cards_by_due_date=cards,
                events=events, recurrence_coverage=coverage, suppressed_duplicates=suppressed_duplicates,
                warnings=sorted(warnings), limitations=[
                    "Projected income and unmaterialized commitments are estimates, not bank confirmations.",
                    "New purchases and unrecorded discretionary spending are not deducted. This remainder is not all freely spendable.",
                    "A purchase's is_paid flag does not prove its card statement was paid; the plan uses future effective bill dates.",
                    "Missing installments use monthly progression from known metadata; final bank statements and refunds may change the amount.",
                    "For the current month, the plan starts with today's balance and only remaining events; it is not a full historical monthly report."])


async def get_monthly_cash_plan(session: AsyncSession, workspace_id: uuid.UUID, month: str) -> dict[str, Any]:
    async with use_timezone(session, workspace_id):
        today = app_today()
        workspace = await session.get(Workspace, workspace_id)
        if workspace is None:
            raise ValueError("Workspace not found")
        accounts = list((await session.scalars(select(Account).where(
            Account.workspace_id == workspace_id, Account.is_closed.is_(False)))).all())
        balances = await account_service.get_accounts(session, workspace_id)
        transactions = list((await session.scalars(select(Transaction).where(
            Transaction.workspace_id == workspace_id).options(selectinload(Transaction.category)))).all())
        recurring = list((await session.scalars(select(RecurringTransaction).where(
            RecurringTransaction.workspace_id == workspace_id).options(selectinload(RecurringTransaction.category)))).all())
        return build_cash_plan(today=today, month=month, currency=workspace.default_currency,
                               accounts=accounts, balances=balances, transactions=transactions, recurring=recurring)
