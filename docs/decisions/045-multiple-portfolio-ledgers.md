# ADR-045: Multiple portfolio ledgers

Status: Accepted (user selected separate active and passive portfolios).

| Alternative | Benefits | Drawbacks |
| --- | --- | --- |
| In-memory balances | Minimal | Lost on restart, no audit history |
| SQLite named books (selected) | Durable, atomic, auditable, no dependency | Single writer; replay cost grows |
| Full accounting service | More reconciliation and settlement features | Premature maintenance burden |

Use separate portfolio UUIDs with unique names in a private SQLite ledger. Store
cash and fill records as explicit JSON fields with Decimal values serialized as
text; SQL indexes the book, entry ID and availability cutoff. This avoids binary
float rounding and a wide nullable table, at the cost of less flexible SQL queries
inside payloads. No generic event bus, ORM or accounting service is needed.

Require timezone-aware effective and available times, normalized to UTC; an
entry cannot be known before it occurs. The caller is responsible for supplying
truthful availability (not backdating an import). Reads require a cutoff and
replay in deterministic effective-time, availability-time, ID order. Identical
retries within a book are harmless; conflicting IDs roll back a batch. Before
commit, replay the full resulting book to reject invalid listing identities or
arithmetic errors. This adds one scan per nonempty batch; batch large imports
and profile before introducing incremental snapshots. No update/delete API or
correction workflow yet. An invalid historical subset may still fail replay;
failures are not suppressed. The ledger does not prevent a caller from assigning
new IDs to the same transaction; broker import deduplication remains pending.

Books stay independent, including when holdings overlap. Market data and ledger
files are separate; simulations should use their own database. This supports
long-term auditability, flexible portfolio mandates and provider independence.
A full security master and account-level reconciliation are deferred; listing
identity checks currently apply within one book. Before real-money use add
corrections, settlement, corporate actions, reconciliation and secure backups.
Reconsider storage only after measured throughput or operational constraints.


---

📡 free trading signals — daily picks → [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
