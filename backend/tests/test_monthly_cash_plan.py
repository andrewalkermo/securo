import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.services.monthly_cash_plan_service import build_cash_plan


@pytest.fixture
def setup_plan():
    cash = Account(id=uuid.uuid4(), name="Cash", type="checking", currency="BRL")
    card = Account(id=uuid.uuid4(), name="Card", type="credit_card", currency="BRL",
                   statement_close_day=30, payment_due_day=7)
    def tx(account=card, **changes):
        values = dict(id=uuid.uuid4(), account_id=account.id, description="Store", amount=Decimal("42.55"),
                      currency="BRL", type="debit", date=date(2026, 11, 10), effective_date=date(2026, 12, 7),
                      source="sync", status="pending", is_paid=True, is_ignored=False)
        values.update(changes)
        return Transaction(**values)
    def rule(account=cash, **changes):
        values = dict(id=uuid.uuid4(), account_id=account.id, description="Salary", amount=Decimal("1000"),
                      currency="BRL", type="credit", start_date=date(2026, 12, 1), next_occurrence=date(2026, 12, 1),
                      frequency="monthly", is_active=True)
        values.update(changes)
        return RecurringTransaction(**values)
    def plan(rows=(), rules=(), month="2026-12"):
        return build_cash_plan(today=date(2026, 11, 29), month=month, currency="BRL", accounts=[cash, card],
                               balances=[dict(name="Cash", type="checking", currency="BRL", current_balance=Decimal("100"))],
                               transactions=list(rows), recurring=list(rules))
    return cash, card, tx, rule, plan


def test_card_paid_flag_is_not_statement_payment(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    payment = tx(cash, amount=Decimal("42.55"), transfer_pair_id=uuid.uuid4(), date=date(2026, 12, 7))
    result = plan([tx(is_paid=True), payment], [rule()])
    assert result["card_bills"] == Decimal("42.55")
    assert result["direct_bills"] == 0
    assert result["projected_cash_after_commitments"] == Decimal("1057.45")


def test_installment_fingerprint_ignores_changing_fraction_suffix_and_mask(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(description=f"Store {n}/6", installment_number=n, total_installments=6,
               installment_purchase_date=date(2026, 8, 10), card_masked_number=None if n == 1 else "1234",
               effective_date=date(2026, n + 8, 7)) for n in range(1, 4)]
    result = plan(rows)
    assert result["card_bills"] == Decimal("42.55")
    future = [e for e in result["events"] if e["origin"] == "installment_forecast"]
    assert len(future) == 1 and future[0]["installment_number"] == 4


def test_materialized_and_ignored_future_installments_are_never_recreated(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    purchase = date(2026, 8, 10)
    rows = [tx(installment_purchase_date=purchase, installment_number=3, total_installments=6, effective_date=date(2026, 11, 7)),
            tx(installment_purchase_date=purchase, installment_number=4, total_installments=6, is_ignored=True)]
    assert plan(rows)["card_bills"] == 0
    rows[1].is_ignored = False
    rows[1].effective_bill_date = date(2027, 1, 7)
    assert plan(rows)["card_bills"] == 0


def test_primary_currency_refunds_and_ignored_opening_rows(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(currency="USD", amount=Decimal("5"), amount_primary=Decimal("28.68")),
            tx(type="credit", amount=Decimal("8.68")), tx(is_ignored=True), tx(source="opening_balance")]
    assert plan(rows)["card_bills"] == Decimal("20.00")


def test_cash_bridge_paid_past_cash_not_subtracted_and_pending_true_counted(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(cash, date=date(2026, 11, 20), status="posted", amount=Decimal("50")),
            tx(cash, date=date(2026, 11, 30), amount=Decimal("20")),
            tx(cash, date=date(2026, 12, 5), amount=Decimal("30"))]
    result = plan(rows, [rule()])
    assert result["bridge_net_until_month"] == Decimal("-20")
    assert result["projected_cash_at_month_start"] == Decimal("80")
    assert result["direct_bills"] == Decimal("30")
    assert result["projected_cash_after_commitments"] == Decimal("1050")


def test_linked_recurring_actual_amount_wins_without_duplicate(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    bill = rule(type="debit", description="Utility", amount=Decimal("300"), start_date=date(2026, 12, 5))
    row = tx(cash, recurring_transaction_id=bill.id, date=date(2026, 12, 5), amount=Decimal("290"))
    result = plan([row], [bill])
    assert result["direct_bills"] == Decimal("290")
    assert len(result["recurrence_coverage"]) == 1


def test_prior_card_purchase_cycle_and_recurrence_end_not_omitted_or_duplicated(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    petz = rule(card, type="debit", description="Petz - parcela 3/3", amount=Decimal("42.55"),
                start_date=date(2026, 9, 29), next_occurrence=date(2026, 11, 29), end_date=date(2026, 11, 29))
    rows = [tx(description="PETZ DIGITAL", installment_purchase_date=date(2026, 9, 29),
               installment_number=2, total_installments=3, effective_date=date(2026, 11, 7))]
    result = plan(rows, [petz])
    assert result["card_bills"] == Decimal("42.55")
    assert len(result["recurrence_coverage"]) == 1
    assert plan(rows, [petz], month="2027-01")["card_bills"] == 0


def test_future_existing_rows_with_inconsistent_total_do_not_duplicate(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    purchase = date(2026, 5, 24)
    rows = [tx(description="Phone 6/18", installment_number=6, total_installments=18,
               installment_purchase_date=purchase, effective_date=date(2026, 11, 7)),
            tx(description="Phone", installment_number=7, total_installments=1,
               installment_purchase_date=purchase),
            tx(description="Phone", installment_number=8, total_installments=1,
               installment_purchase_date=purchase, effective_date=date(2027, 1, 7))]
    assert plan(rows)["card_bills"] == Decimal("42.55")


def test_drifting_purchase_dates_with_existing_future_series_do_not_infer_again(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(description="Store 2/8", installment_number=2, total_installments=8,
               installment_purchase_date=date(2026, 10, 8), effective_date=date(2026, 11, 7)),
            tx(description="Store 3/8", installment_number=3, total_installments=8,
               installment_purchase_date=date(2026, 11, 8))]
    for n in range(4, 9):
        rows.append(tx(description=f"Store {n}/8", installment_number=n, total_installments=8,
                       installment_purchase_date=date(2026, 11, 8), date=date(2026, 12, 8),
                       effective_bill_date=date(2027, 1, 7)))
    assert plan(rows)["card_bills"] == Decimal("42.55")


def test_bank_charge_and_recurring_placeholder_are_one_cash_event(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(description="IFD IFOOD CLUB", amount=Decimal("12.90")),
            tx(description="iFood Club", amount=Decimal("13.50"), source="recurring")]
    result = plan(rows)
    assert result["card_bills"] == Decimal("12.90")
    assert len(result["suppressed_duplicates"]) == 1


def test_recurring_placeholder_already_covers_virtual_installment(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    rows = [tx(description="PET LOVE CLUBE KLUA", installment_number=3, total_installments=12,
               installment_purchase_date=date(2026, 9, 1), effective_date=date(2026, 11, 7)),
            tx(description="Petlove Clube - plano 12x", source="recurring")]
    # Spaces in a merchant name should not create a second obligation.
    assert plan(rows)["card_bills"] == Decimal("42.55")


def test_merchant_prefix_and_ignored_recurring_occurrence_are_respected(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    subscription = rule(card, type="debit", description="Viki (Google Play)", amount=Decimal("25.99"),
                        start_date=date(2026, 11, 4), next_occurrence=date(2026, 12, 4))
    ignored = tx(description="Viki (Google Play)", date=date(2026, 11, 4), is_ignored=True,
                 recurring_transaction_id=subscription.id, source="recurring", amount=Decimal("25.99"))
    actual = tx(description="DL GOOGLE VIKI A", amount=Decimal("25.99"))
    assert plan([ignored, actual], [subscription])["card_bills"] == Decimal("25.99")
    rows = [tx(description="130 - RIACHUELO - SALV", installment_number=2, total_installments=3,
               installment_purchase_date=date(2026, 10, 14), effective_date=date(2026, 11, 7)),
            tx(description="Riachuelo - parcelas 3/3", source="recurring")]
    assert plan(rows)["card_bills"] == Decimal("42.55")


def test_annual_income_is_not_presented_as_monthly_salary_surplus(setup_plan):
    cash, card, tx, rule, plan = setup_plan
    bonus = rule(description="Annual bonus", amount=Decimal("500"), frequency="yearly",
                 start_date=date(2026, 12, 18))
    result = plan([tx(amount=Decimal("900"))], [rule(), bonus])
    assert result["month_income_less_commitments"] == Decimal("600")
    assert result["annual_income_forecast"] == Decimal("500")
    assert result["month_net_without_annual_income"] == Decimal("100")


@pytest.mark.parametrize("month", ["2026-00", "2026-13", "2026-1", "2026-10", "2030-01"])
def test_invalid_or_unbounded_month_rejected(setup_plan, month):
    with pytest.raises(ValueError):
        setup_plan[-1](month=month)
