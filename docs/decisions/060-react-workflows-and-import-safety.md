# ADR-060 — React workflow migration and concurrent import safety

Status: Implemented; local browser parity pending. Implements ADR-058/059.

## Review

| Decision | Benefits | Costs / limits |
| --- | --- | --- |
| Extend existing API over shared stores | No duplicate accounting, preserved exact decimal semantics | More API contracts |
| Retain Streamlit until local parity | Working fallback, lower migration risk | Temporary duplicate UI |
| Registered listings for new React fills and downloads | Stable identities and source independence | Adoption required for legacy IDs |
| Verify history fingerprint before freeze | Avoid freezing revised observations not displayed | Repeat query and hashing |
| Linux per-provider advisory file lock | Prevent concurrent alias conflicts across local entry paths | Serial requests per provider, Unix-specific implementation |

Compared with an in-memory browser accounting implementation, direct reuse of the
ledger is simpler and safer. Use separate manual and simulated files, server-side
recording time, signed decimal text, and stable entry IDs for retries. No schema
changes. Existing historical records are not edited. No new frontend library is
needed; reuse the existing SVG plotting approach for synthetic equity. Do not
persist private transaction drafts in browser storage. Drafts survive in-app
navigation, but reload resets them; check history by entry ID before retrying
an uncertain write with a different ID. Current ledger metadata aids registry
adoption, but users verify asset class and identity. Registry is not a historical
security master; legacy CLI/Streamlit writers remain compatible.

The server reconstructs the selected history and compares a fingerprint including
source, interval, cutoff and exact bar payload. A late import changing the result
requires reloading before freezing. Existing JSON artifacts remain unchanged.
Avoid server-side draft storage or a new experiment schema until necessary.

Provider mappings previously had a read/check/write race. Hold a per-provider
advisory lock across validation, fetch, archive and insertion, including CLI,
API and Streamlit imports. This is appropriate for the local Linux target and
current daily request rates. It is not a distributed lock or quota scheduler.
Do not unlink active lock files; do not use network filesystems for this design.
Provider-specific aliases remain in archives; no implicit dataset mixing.

## Reconsideration

Retire Streamlit only after local browser smoke tests cover all migrated flows.
Reconsider lock implementation when supporting non-Unix or remote workers.
Add scheduling and durable quota accounting only when implementing acquisition
jobs. Add stronger cross-ledger identity policies as legacy writers migrate.
No trading authorization, brokerage connection, paid services or remote exposure.
