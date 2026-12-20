# ADR-066 — Explicit CAD portfolio reporting

Status: Implemented, local verification pending.

Context: CAD is the reporting currency; native balances must stay authoritative.

Options: defer consolidation, implicit latest FX, or explicit source-specific
observations. Choose explicit conversion: decimal CAD per foreign unit, honest
availability and maximum age. Reuse native valuation. Convert each holding for
gross exposure even if net currency totals cancel. Selected books remain within
one ledger and retain individual holdings. Manual rates use separate namespaces.
Free BoC Valet daily USD/CAD averages provide an initial adapter; conservative
start-of-observation-date freshness and actual retrieval availability are not
publication or intraday execution timestamps.

Benefits: exact, inspectable reporting and provider independence with minimal
SQLite infrastructure. Drawbacks: explicit source/age selection, no FX trades,
limited initial currency coverage and inability to report CAD if rates are stale.
No schema migration, paid data or silent substitution. Reconsider when intraday
FX, additional currencies or time-series performance require more data.
