# ADR-046: Native-currency valuation

Status: Accepted under delegated engineering defaults.

| Alternative | Benefits | Drawbacks |
| --- | --- | --- |
| No valuation | No new code | Cannot assess marked portfolio state |
| Native-currency completed-bar valuation (selected) | Small, transparent, source-independent | No consolidated base-currency total |
| Automatic FX and price retrieval | Convenient consolidated value | Unresolved FX sources, freshness and fallback policies |

Use open-position listing metadata from replay and a caller-selected mapping of
normalized bars. Reject missing or mismatched marks, bars not yet available at
the requested cutoff, and marks older than the caller's explicit maximum age.
Measure mark age from bar end, not receipt time. Convert the stored floating-point
close via Decimal(str(close)); this preserves its represented decimal value,
not precision lost upstream. Multiply by signed quantity with existing exact
financial arithmetic and combine with cash only in the same currency.

Replay retains listing metadata for open positions and rejects conflicting
instrument, venue or currency for a single listing ID. A symbol change is
allowed. This is a small retrofit needed to avoid guessing currencies. The
caller must obtain the snapshot at the same cutoff and choose the dataset
explicitly (Bar itself does not carry dataset provenance). A stale or unavailable
mark produces an error rather than a misleading partial portfolio total.

This supports responsive, reproducible valuation without coupling to providers,
FX services or broker APIs. It is a trade-date estimate, not settled cash, a
reconciled net asset value, a total-return calculation or trading authorization.
No handling of splits/dividends yet; corporate actions can invalidate values.
Add point-in-time FX and corporate-action handling when consolidated reporting
or validated backtests require them. Live use requires reconciliation and risk.

The CLI now selects latest known marks explicitly through `BarStore.latest`; see
ADR-048. This does not change the pure valuation contract.


---

📡 daily picks: [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
