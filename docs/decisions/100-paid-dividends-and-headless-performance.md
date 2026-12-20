# ADR-100 — Paid cash dividends and headless performance

Status: Implemented; locked environment and local data verification pending.

## Decision

Advance Gate 2 independently of ongoing financial feature collection. Add an
explicit immutable paid cash dividend entry, with stable listing and transaction
identity, gross cash and withholding in one payment currency, and a bounded
local source reference. Payment currency may differ from quote currency. Record
only an observed payment at its effective timestamp and actual receipt cutoff;
credit gross less withholding, with exact Decimal arithmetic. No entitlement,
accrual, per-share rate, tax refund, return of capital, stock dividend, or FX
conversion is inferred. Payment can follow sale of the position. A previously
known listing identity must match; a payment alone does not open a position.

Reuse the append-only ledger, atomic replay checks and existing UUID retry
contract. No SQL schema migration; existing payloads remain readable. Old
versions cannot read new dividend entries, so do not revert to an old binary
after recording them. The CLI requires an explicit stable ID and confirmation;
reference is provenance, not a globally unique deduplication key. Never add a
second record for a previously recorded cash movement or imported transaction.
No automatic conversion of old entries. Statement CSV format is unchanged.

Paid dividends contribute net income to marked performance; they cannot be
classified as an external cash flow. CLI `cash-flows`, `classify-cash` and
`performance` reuse the existing fixed knowledge cutoff, saved label versions,
explicit marks and single-currency Modified Dietz calculation. Classification
requires confirmation and disjoint IDs. Unclassified cash blocks performance;
new labels become visible only at a later knowledge cutoff. The existing GUI
can display the net cash entry; the full dividend breakdown is in CLI history
and the local API. No new interactive transaction form or worker task.

## Alternatives and limits

An untyped cash movement plus manually saved internal label is compatible but
loses explicit source/security and withholding semantics and permits erroneous
external classification. A full corporate-action engine is premature until
split ordering, mark conventions, cash-in-lieu and correction policies are
specified. Use the smallest additive change; no dependency, financial-record
deletion, broker connection, spending, allocation or execution authorization.
Cash balances remain trade-date/unreconciled, not buying power or tax records.
Actual statement coverage and net return are not verified by synthetic tests.


---

📡 Signals: [free trading signals — daily picks](https://194-242-56-10.sslip.io/m/gh)
