# ADR-064: Market coverage, provider comparison and native exposure

Status: Accepted; local interface verification pending.

## Context

The user wants a responsive portfolio workspace and independent providers (D02,
D05, D07). Stored series alone conceal missing watchlist observations. Native
cash and net values do not expose individual holding concentration. FX data and
historical security calendars are not yet available.

## Alternatives and review

- Automatically reconcile or blend provider prices: convenient, but obscures
  provenance, revision timing and potentially different conventions. Reject.
- Show only independent series: minimal code, but leaves comparison manual.
- Compare explicitly chosen normalized histories: selected. Reuse cutoff-aware
  queries and exact bar intervals; preserve both providers. Show coverage using
  existing registry and catalog rather than adding another state store.
- Convert portfolio values using assumed FX: reject; misleading risk and value.
- Native-currency gross exposure: selected. Reuse validated holding marks, use
  exact signed monetary values, group absolute values by currency and exclude
  cash from gross holdings. Display percentages rounded to two decimals only.

## Consequences

Comparison uses same listing, range, cutoff and declared convention suffix from
separate source namespaces. It reports unmatched intervals and signed basis-point
changes relative to the reference close; default display threshold 10 bps, user
adjustable. This is a diagnostic, not a vendor quality rating, frozen experiment
or missing-session detector. No new dependencies or migrations. Additional reads
and per-position arithmetic are acceptable at current portfolio sizes. Revisit
query/index design only with measured workload. Add explicit time-aware FX marks
before consolidated CAD allocation; add verified calendars before classifying
missing sessions. Keep safety checks and source provenance authoritative.


---

[📡 free trading signals — daily picks](https://194-242-56-10.sslip.io/m/gh)
