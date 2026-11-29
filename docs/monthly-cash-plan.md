# Monthly cash commitments for the agent

The compatibility fork adds the read-only `get_monthly_cash_plan(month="YYYY-MM")`
tool. Financial logic lives in `monthly_cash_plan_service`; the MCP adapter
resolves the authorized workspace and serializes Decimal values without doing
money arithmetic in floats. Today follows the workspace/application clock.

The tool distinguishes:

- Current liquid account balances, from the account service rather than manual
  opening-balance columns. Investments and card credit limits are not cash.
- Income and direct cash commitments, with a bridge from today to a future month.
- Card charges attributed by effective/reporting override date, not purchase date.
- Missing later installments inferred from purchase/series metadata, as virtual
  estimates, without writing bank transactions.
- Recurrences not already represented by recorded events. Linked occurrences,
  deliberately ignored occurrences, unique matches and bank charges replacing
  generated placeholders produce coverage/suppression evidence.

Synced purchase `is_paid` flags are not statement-payment proof. Transfers and
technical opening rows are not counted as spending. A recorded future
installment, including a rescheduled/ignored one, is not recreated. Changing
fraction suffixes and provider purchase-date drift must not create new series
when merchant, amount and inferred first billing period identify the same one.

`month_income_less_commitments` is the month's inflow less its commitments.
`projected_cash_after_commitments` also includes today's cash and the bridge.
`month_net_without_annual_income` removes forecast annual recurring income, so a
bonus does not make the normal salary look sufficient. These are different
questions and should be shown separately.

The response includes dated events, card subtotals by effective due date,
recurrence coverage, suppressed placeholder IDs, warnings, and the lowest daily
projected cash balance. Ambiguous recurring coverage is reported and included
conservatively rather than silently omitted.

This is not a guarantee of freely spendable money. Future salary, variable bills,
FX and unimported installments remain estimates. New purchases and unrecorded
discretionary spending are not deducted. Early card prepayments and final bank
statement adjustments need reconciliation before promising an exact future bank
balance. Existing ledger rows are not edited or deleted by this tool.

This new feature remains in the maintenance fork. The upstream adapter PR #2027
does not include it; discuss the feature's cash/bill semantics with maintainers
before proposing a separate upstream PR, as CONTRIBUTING.md requires.
