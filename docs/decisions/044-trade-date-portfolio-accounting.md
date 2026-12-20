# ADR-044: Initial portfolio accounting

Status: Accepted under delegated engineering defaults; extended by ADR-045/046.

| Alternative | Benefits | Drawbacks |
| --- | --- | --- |
| Update balances directly | Minimal code | No reconstruction or duplicate detection from input history |
| Replay cash movements and fills (selected) | Deterministic, testable, transparent, provider-independent | Replays the supplied history; persistence and corrections not implemented |
| General double-entry accounting system | Comprehensive bookkeeping and auditability | More concepts, policies and code than current equities/ETF scope needs |

Use signed Decimal quantities (positive buy, negative sell), exact monetary
arithmetic and independent cash balances by currency. A fill carries the listing
and price per share, with an optional fee in its actual currency. Replay entries
in caller-supplied order, reject duplicate entry IDs and derive balances. Zero
positions are omitted. Reuse the existing 38-digit arithmetic context, including
for quantity and price multiplication, without depending on ambient precision.

This is a small pure computation for transparent portfolio state. It accepts
observed negative cash and short positions without authorizing either. Risk
constraints belong in the future decision/execution layer. It does not compute
settled cash, tax lots, P&L, FX conversions, corporate actions, interest, valuation,
account reconciliation or account aggregation. The caller supplies already-known
entries; there is not yet durable event storage or a historical cutoff for ledger
entries. Do not use these balances for live execution or tax reporting.

The design converges at a reusable single-book balance calculation rather than a
full accounting service. Before durable ledgers and reconciliation, establish
which portfolios/accounts the user wants to manage. Add timestamps and reference
identity at the persistence boundary; keep source data independent. Revisit
incremental snapshots only if replay cost becomes measurable.

## Subsequent review

ADR-045 implements durable, separate books and cutoff-based replay. Replay now
rejects incompatible instrument, venue or currency assignments for a listing ID
and retains listing metadata for open positions so ADR-046 can value them without
guessing their currency. A symbol rename alone is permitted. Cross-book identity
reconciliation still requires a security master. `PortfolioSnapshot` now has a
third required field, `listings`; use `replay` or `PortfolioStore.snapshot` to
construct it. The original limitations above are historical where superseded.


---

📡 daily picks: [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
