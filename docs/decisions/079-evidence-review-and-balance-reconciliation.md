# ADR-079: Timestamped evidence assessments and read-only balance reconciliation

Status: implemented within ADR-058 approval boundaries.

## Context

Imported headlines are useful only if their relevance can be assessed and linked
to actual exposures. Portfolio management also requires checking whether known
ledger entries reproduce an external account balance. Neither task should
silently rewrite the original source or financial records.

## Decisions and trade-offs

- Append evidence assessments to an additive `information_reviews` table in
  the existing evidence database. Store a manual priority, explicit listing
  links, a note, receipt timestamp and prior review ID. Preserve original
  evidence and use the last assessment known at each query cutoff. Exact
  retries are idempotent; stale edits conflict. Read-only inspection of old
  databases does not create tables. Backups already copy this database.
  Historical review links also block automatic registry ID repair. Compared to
  editing original JSON, this preserves causality and auditability; compared
  with a separate event platform, it is one table and one index. Search may
  incur additional SQL work; measure before adding infrastructure.
- Compare a complete normalized balance snapshot against the existing ledger.
  Use exact native-currency amounts and listing UUIDs, with an explicit
  statement effective time distinct from the information cutoff. Old entries
  imported later can be included when appropriate without inventing when they
  were known. Missing balance keys are zero only under the complete-snapshot
  assumption. Reject duplicates and malformed amounts; do not retain submitted
  balances or write ledger adjustments. The normalized CSV requires manual
  preparation, but avoids broker coupling and does not pretend to reconcile
  settlement, buying power, tax lots or unsupported corporate actions.
- A small uniform price-shock calculation uses the existing validated signed
  holding marks. Cash and FX rates remain fixed; show native changes and CAD
  changes when the existing CAD valuation succeeds. No probability, portfolio
  correlation, trading control, liquidity impact or approved real-money limit
  is implied. A simple deterministic scenario is preferable to uncalibrated VaR
  or a new risk engine at this stage.

## Follow-up

Use the GUI to validate review, filters, reconciliation and stress output on
simulated portfolios. Expand source diagnostics, cash-flow-aware performance,
corporate actions and independent simulation constraints incrementally. Do not
connect actual brokerage accounts, transmit private data to external AI or
establish real-money limits without separate approval. Mean reversion remains
parked.


---

📡 daily picks: [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
