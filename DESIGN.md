# A tour of the application

## Follow a portfolio through the system

1. The [React workspace](frontend/src/main.tsx) sends requests through a [typed client](frontend/src/api.ts) to [FastAPI](src/quant_platform/api.py). The same Python calculations are available to scripts and tests without running a server.
2. The [SQLite portfolio store](src/quant_platform/data/portfolios.py) separates books and preserves events. Effective time answers when a trade changed holdings. Knowledge time answers when the system could have used that information. A correction entered today can change a restated balance without changing what was known yesterday.
3. [Replay](src/quant_platform/domain/portfolio.py) applies ordered events using stable listing identifiers and decimal money. The [valuation layer](src/quant_platform/domain/valuation.py) checks availability and age before applying marks. It keeps currencies separate until explicit conversion.
4. [Reconciliation](src/quant_platform/reconciliation.py) compares the resulting balances to statement evidence. A discrepancy remains visible for review. A comparison cannot silently rewrite the ledger.

Try changing the cutoff in [the accounting example](accounting/example.py) to the market close. The price describes that close but arrives one minute later. Valuation rejects it. The [regression test](accounting/test_example.py) also covers stale marks and duplicate events.

## Follow a simulated order

Start at [portfolio_demo.py](src/quant_platform/portfolio_demo.py). The example supplies aligned bars for two fictional listings. The [simulator](src/quant_platform/portfolio_simulation.py) evaluates orders against shared cash and [risk constraints](src/quant_platform/risk.py), applies modeled fills and tracks equity. Inspect the attempts alongside the benchmark in the [workspace screenshot](docs/demo.png).

The simulator reuses the accounting accumulator in memory. That keeps fees and position updates consistent without posting hypothetical trades to a recorded account. Its aligned bars and single currency limit the markets it can model.

## Why a local application?

SQLite and a single API keep setup small and transactions local. A separate [worker](src/quant_platform/worker.py) can collect data independently of the interface. The tradeoff is dependence on the local machine for availability, backups and access control. The service assumes a trusted user. The older [Streamlit interface](src/quant_platform/workspace.py) remains alongside React.

[Selected design decisions](docs/decisions) document alternatives and constraints. Their original numbering is preserved. References to other decisions describe the wider development history.

## Two different kinds of replay

The [historical ranking study](replay.py) works with normalized wealth and total-return growth factors. Separate dividend credits would double count distributions. For wealth V, drifted positions h, target weights w and one-sided cost c, it solves for investable wealth A after turnover.

```math
A = V - c \sum_i |A w_i - h_i|
```

Opening and closing one unchanged position leaves (1 − c)/(1 + c) of starting wealth. [Tests](test_published_studies.py) cover that identity, drift, missing returns, ties and filing dates. The [methods](METHODS.md) explain the historical sample and the limits of the comparison.


---

📡 free trading signals — daily picks → [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
