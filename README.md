> 📡 **free trading signals — daily picks** · [open →](https://194-242-56-10.sslip.io/m/gh)

# Portfolio research and backtesting

I built a local application to answer two questions: What did a portfolio own at a given time, and how would a different investment decision have changed the outcome using only information available then?

The React and TypeScript workspace connects to a Python FastAPI service backed by SQLite. Recorded trades and simulated fills share the same accounting rules. Experiments can freeze their inputs so later data revisions do not silently change a result.

[System design](DESIGN.md) · [Accounting engine](src/quant_platform/domain/portfolio.py) · [Simulation](src/quant_platform/portfolio_simulation.py) · [Research findings](#a-strategy-i-rejected)

[![The research workspace showing a synthetic simulation, fills and equity over time](docs/sim.png)](docs/demo.png)

## Try it locally

Use Python 3.13 with [uv](https://docs.astral.sh/uv/) on Linux or macOS. The examples require no credentials or market data.

```sh
git clone https://github.com/GradyThompson/portfolio-research.git
cd portfolio-research
uv sync --locked
uv run python -m accounting.example
uv run python -m quant_platform.portfolio_demo
```

The first example ends with 20 shares, USD 607.50 cash and USD 1,027.50 total value. The second prints a simulated strategy and a benchmark with the same starting capital.

### Open the application

Use Node 22.12 or later in the 22 series and npm.

```sh
npm --prefix frontend ci
npm --prefix frontend run build
uv run python -m quant_platform.launch --built --no-worker
```

Open [the workspace](http://127.0.0.1:5173) and choose **Research → Portfolio research → Run synthetic portfolio demo**. Compare the two equity curves, then scroll down to inspect individual order attempts. [See the full example](docs/demo.png). Stop the server with Ctrl+C.

Keep the service on localhost. This is a single-user research application. The demo leaves background collection off. Other screens can require local imports, provider permissions or credentials. Use fictional accounts when exploring. The software does not submit broker orders.

## A strategy I rejected

A five-stock earnings rule returned **95.21%** from November 2011 to November 2015 after modeled costs of 25 basis points per side. The dividend-inclusive S&P 500 returned approximately **81.69%** over the same period.

Removing any one of four issuers and rerunning selection erased the lead. Delaying selection by one quarter also erased it. The return study used just 20 retrospectively selected issuers despite a wider audit of 6,505 holdings records across 13 SPY disclosures. I found insufficient evidence to deploy the rule.

[![Sensitivity of the historical result to excluding one issuer](preview.png)](report.html)

Download [report.html](report.html) and open it locally to vary costs, issuer exclusions and return histories. The report contains precomputed historical results. The app screenshots show separate fictional examples. See [methods and data requirements](METHODS.md) for the replay and a longer study of value portfolios.

## Explore the implementation

| Question | Code | Verification |
|---|---|---|
| How do fees, dividends and splits affect balances? | [Ledger replay](src/quant_platform/domain/portfolio.py) | [Accounting tests](tests/unit/test_portfolio.py) |
| Can a valuation use a price that arrived late? | [Valuation](src/quant_platform/domain/valuation.py) | [Cutoff example](accounting/test_example.py) |
| How do trades compete for cash? | [Portfolio simulator](src/quant_platform/portfolio_simulation.py) | [Simulation tests](tests/unit/test_portfolio_simulation.py) |
| How do statement balances compare with the ledger? | [Reconciliation](src/quant_platform/reconciliation.py) | [Integration tests](tests/integration/test_reconciliation.py) |

Run `uv run pytest` for the Python suite. [CI](.github/workflows/ci.yml) also checks formatting, lint, Python types and the production frontend build.

This public snapshot includes the application, tests and selected research. It omits personal records, raw vendor histories, private operations and development history. Reproducing historical returns requires separately sourced inputs. I used AI assistance for implementation, research iteration and testing.


---

### 📡 Daily signals

- free trading signals — daily picks → https://194-242-56-10.sslip.io/m/gh
- [Get the picks →](https://194-242-56-10.sslip.io/m/gh)
