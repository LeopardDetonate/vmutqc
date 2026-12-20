# ADR-135 — Durable simulated order intents

Use one additive table in the existing simulated ledger. Through the CLI,
require explicit confirmation and a registered listing ID for submission.
Persist the caller's stable order ID, book, listing, signed decimal shares,
expiry and actual UTC submission time. A repeat with equivalent inputs is
idempotent, including after a terminal state. Reusing an ID with different
inputs or a different book fails. Identical orders are allowed under different
IDs. The existing offline registry repair refuses to remap referenced IDs.

Inspect a single record by book and ID at a UTC knowledge cutoff. A record
appears at submission and expires at the stated deadline, inclusive. Explicit
cancellation before the deadline records its actual time once. It is visible
only at or after that time and remains terminal after the deadline. Sample
write times under the SQLite write lock so competing operations serialize.
Deriving expiry at read time avoids background writes and works across
restarts. Keep the table in the existing simulated ledger backup scope.

Defer a separate queue and a worker until there are eligible execution
observations and explicit fill, independent risk and reconciliation rules.
The intent records planned shares and timestamps. It does not reserve cash
or inventory, authorize a future fill, ingest a prediction, or write an
accounting entry. ADR-081 modeled-close receipts remain a distinct workflow.
Synthetic lifecycle tests support engineering verification only. Prospective
performance and live authorization require their own evidence and approvals.


---

📡 Signals: [free trading signals — daily picks](https://194-242-56-10.sslip.io/m/gh)
