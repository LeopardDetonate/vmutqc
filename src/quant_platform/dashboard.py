"""Private, read-only local HTML reports; no server or browser scripts."""

import argparse
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, DecimalException
from html import escape
from pathlib import Path
from typing import cast

from quant_platform.artifacts import write_private
from quant_platform.data.bars import BarStore
from quant_platform.data.portfolios import PortfolioStore
from quant_platform.data.valuation import stored_value
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money
from quant_platform.experiments import load_experiment
from quant_platform.research import PriceHistory
from quant_platform.simulation import Simulation


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    if not rows:
        return "<p class='muted'>No records.</p>"
    headings = "".join(f'<th scope="col">{escape(header)}</th>' for header in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        f'<div class="scroll"><table><thead><tr>{headings}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _cards(items: list[tuple[str, str]]) -> str:
    return (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><span>{escape(label)}</span><strong>{escape(text)}</strong></div>'
            for label, text in items
        )
        + "</div>"
    )


def _money_cards(amounts: dict[Currency, Money], label: str) -> str:
    return _cards(
        [
            (f"{currency.code} {label}", str(amount.amount))
            for currency, amount in sorted(amounts.items(), key=lambda item: item[0].code)
        ]
        or [(label.capitalize(), "No entries")]
    )


def _chart(values: list[float], label: str) -> str:
    if len(values) < 2:
        return "<p class='muted'>At least two observations are needed for a chart.</p>"
    low, high = min(values), max(values)
    scale = max(abs(low), abs(high)) or 1.0
    spread = high / scale - low / scale
    points = " ".join(
        f"{55 + 725 * i / (len(values) - 1):.2f},"
        f"{175 - 145 * (number / scale - low / scale) / spread if spread else 100:.2f}"
        for i, number in enumerate(values)
    )
    return (
        f'<svg viewBox="0 0 800 200" role="img" aria-label="{escape(label)}">'
        '<path d="M55 30H780 M55 103H780 M55 175H780" stroke="#b7c6d4" '
        'stroke-dasharray="4 4" fill="none"/>'
        f'<text x="5" y="34">{high:.5g}</text><text x="5" y="179">{low:.5g}</text>'
        f'<polyline points="{points}" fill="none" stroke="#087e8b" stroke-width="2.5"/>'
        "</svg>"
    )


def _history(history: PriceHistory) -> str:
    label = escape(f"{history.dataset} | {history.listing_id}")
    cutoff = escape(history.as_of.isoformat())
    result = (
        f'<section id="research"><h2>Frozen price history</h2><p>{label}<br>Cutoff: {cutoff}</p>'
    )
    if not history.bars:
        return result + "<p>No observations.</p></section>"
    closes = [bar.close for bar in history.bars]
    result += _cards(
        [
            ("Observations", str(len(closes))),
            ("Latest raw close", f"{closes[-1]:.8g}"),
            ("Close range", f"{min(closes):.8g} – {max(closes):.8g}"),
        ]
    )
    result += _chart(closes, "Raw close by observation order")
    result += (
        '<p class="muted">Observation order, not elapsed time. '
        "Not total returns or trading performance.</p>"
    )
    return (
        result
        + "<details><summary>Observation records</summary>"
        + _table(
            ("Bar end (UTC)", "Available (UTC)", "Raw close"),
            [
                (bar.end.isoformat(), bar.available_at.isoformat(), str(bar.close))
                for bar in history.bars
            ],
        )
        + "</details></section>"
    )


def _page(title: str, sections: list[str]) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
        f"<title>{escape(title)}</title><style>"
        ":root{color-scheme:light;--ink:#172a3d;--muted:#52667a;--line:#d9e2eb;"
        "--panel:#fff;--accent:#087e8b}*{box-sizing:border-box}"
        "body{font:15px/1.5 system-ui;margin:0;background:#eef3f7;color:var(--ink)}"
        "header{background:#172a3d;color:white;padding:1.5rem max(1rem,calc((100% - 1150px)/2))}"
        "header h1{margin:0;font-size:1.75rem}header p{margin:.35rem 0 0;color:#d0dce8}"
        "main{max-width:1182px;margin:0 auto;padding:1rem}nav{display:flex;gap:1rem;"
        "flex-wrap:wrap;margin:0 0 1rem}nav a{color:#086b78;font-weight:650}"
        "section{background:var(--panel);border:1px solid var(--line);border-radius:12px;"
        "padding:1.2rem;margin-bottom:1rem}h2{margin:0 0 .8rem;font-size:1.25rem}"
        "h3{margin:1.2rem 0 .5rem;font-size:1.05rem}.muted{color:var(--muted)}"
        ".notice{border-left:4px solid #b7832c;background:#fff9ec;padding:.7rem 1rem;"
        "margin:0 0 1rem;color:#624818}.cards{display:grid;"
        "grid-template-columns:repeat(auto-fit,minmax(min(100%,170px),1fr));gap:.65rem}"
        ".card{background:#f4f8fa;border:1px solid var(--line);padding:.75rem;border-radius:8px;"
        "min-width:0}.card span{display:block;color:var(--muted);font-size:.8rem}"
        ".card strong{display:block;font-size:1.25rem;overflow-wrap:anywhere}"
        ".scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;margin:.55rem 0 1rem;"
        "font-variant-numeric:tabular-nums}td,th{padding:.6rem;text-align:left;"
        "border-bottom:1px solid var(--line);overflow-wrap:anywhere}th{font-size:.78rem;"
        "color:var(--muted);background:#f4f8fa}svg{width:100%;max-height:260px}"
        "svg text{font-size:10px;fill:var(--muted)}p{overflow-wrap:anywhere}"
        "summary{cursor:pointer;color:#086b78;font-weight:650}details{margin:.65rem 0}"
        "@media(max-width:600px){main{padding:.6rem}section{padding:.8rem}td,th{padding:.45rem}}"
        "</style></head><body>" + "\n".join(sections) + "</main></body></html>\n"
    )


def render_dashboard(
    data: Path,
    *,
    ledger: str,
    as_of: datetime,
    history: PriceHistory | None = None,
    dataset: str | None = None,
    max_age: timedelta | None = None,
) -> str:
    """Render one selected ledger and catalog; optional marks must be explicit."""
    if ledger not in ("simulated", "manual"):
        raise ValueError("Unknown ledger")
    cutoff = utc_timestamp(as_of)
    if history is not None and history.as_of > cutoff:
        raise ValueError("Experiment cutoff exceeds dashboard cutoff")
    if (dataset is None) != (max_age is None):
        raise ValueError("Dataset and maximum mark age must be supplied together")
    if max_age is not None and max_age < timedelta(0):
        raise ValueError("Maximum mark age must be nonnegative")
    if dataset is not None and (not dataset or dataset != dataset.strip()):
        raise ValueError("Invalid valuation dataset")
    market_path = data / "market.sqlite"
    market = BarStore(market_path, read_only=True) if market_path.is_file() else None
    catalog = market.catalog(as_of=cutoff) if market is not None else []
    ledger_path = data / f"{ledger}-portfolios.sqlite"
    store = PortfolioStore(ledger_path, read_only=True) if ledger_path.is_file() else None
    books = store.portfolios() if store is not None else []
    sections = [
        f"<header><h1>Quant Platform</h1><p>{ledger.upper()} ledger · "
        f"{escape(cutoff.isoformat())}</p></header><main>",
        '<nav aria-label="Sections"><a href="#portfolios">Portfolios</a>'
        '<a href="#market">Market data</a>'
        + ('<a href="#research">Research</a>' if history is not None else "")
        + "</nav>",
        '<p class="notice">Local snapshot, not live. Unreconciled trade-date cash and positions; '
        "not buying power or trading authorization. No FX consolidation. "
        "Portfolio names are current.</p>",
        _cards(
            [
                ("Portfolios", str(len(books))),
                ("Market series", str(len(catalog))),
                ("Datasets", str(len({row[0] for row in catalog}))),
            ]
        ),
        '<section id="portfolios"><h2>Portfolios</h2>',
    ]
    if dataset is not None:
        sections.append(
            f"<p>Mark source: {escape(dataset)} · maximum age: {escape(str(max_age))}</p>"
        )
    else:
        sections.append(
            '<p class="muted">Valuation disabled: select a dataset and maximum price age.</p>'
        )
    if store is None:
        sections.append("<p>No ledger file; nothing created.</p>")
    elif not books:
        sections.append("<p>No portfolios.</p>")
    else:
        for book in books:
            snapshot = store.snapshot(book.portfolio_id, as_of=cutoff)
            sections.append(f"<h3>{escape(book.name)}</h3>")
            sections.append(_money_cards(snapshot.cash, "cash"))
            if dataset is not None and max_age is not None:
                try:
                    totals = stored_value(
                        snapshot, market, dataset=dataset, as_of=cutoff, max_age=max_age
                    )
                except (ValueError, DecimalException) as exc:
                    sections.append(
                        f'<p class="notice">Valuation unavailable: {escape(str(exc))}</p>'
                    )
                else:
                    sections.append(_money_cards(totals, "marked value"))
            sections.append(
                _table(
                    ("Symbol", "Venue", "Currency", "Quantity", "Listing ID"),
                    [
                        (
                            listing.symbol,
                            listing.venue_mic,
                            listing.currency.code,
                            str(snapshot.positions[id_]),
                            str(id_),
                        )
                        for id_, listing in snapshot.listings.items()
                    ],
                )
            )
    sections.append(
        '</section><section id="market"><h2>Market data catalog</h2>'
        '<p class="muted">Raw close and bar age are separate from recorded availability; '
        "catalog is not a freshness guarantee.</p>"
    )
    if market is not None:
        rows: list[tuple[str, ...]] = []
        for source, id_, at in catalog:
            bar = market.latest(source, id_, as_of=cutoff)
            rows.append(
                (
                    source,
                    str(id_),
                    str(bar.close) if bar else "—",
                    bar.end.isoformat() if bar else "—",
                    str(cutoff - bar.end) if bar else "—",
                    at.isoformat(),
                )
            )
        sections.append(
            _table(
                (
                    "Dataset",
                    "Listing ID",
                    "Raw close",
                    "Bar end (UTC)",
                    "Bar age",
                    "Latest availability (UTC)",
                ),
                rows,
            )
        )
    else:
        sections.append("<p>No market database; nothing created.</p>")
    sections.append("</section>")
    if history is not None:
        sections.append(_history(history))
    return _page("Quant Platform", sections)


def render_simulation(result: Simulation) -> str:
    """Separate exploratory report; never load or modify actual portfolios."""
    final = result.points[-1].equity
    peak = result.initial_cash.amount
    drawdown = Money(Decimal(0), final.currency)
    for point in result.points:
        peak = max(peak, point.equity.amount)
        loss = Money(peak, final.currency) - point.equity
        if loss.amount > drawdown.amount:
            drawdown = loss
    filled = sum(attempt.fill is not None for attempt in result.attempts)
    # Decimal ratios are presentation only; exact amounts remain in the cards/table.
    high = max(point.equity.amount for point in result.points)
    context = Context(prec=16)
    chart = _chart(
        [float(context.divide(point.equity.amount, high)) for point in result.points],
        "Equity relative to maximum observed equity",
    )
    return _page(
        "Exploratory simulation",
        [
            "<header><h1>Simulation laboratory</h1>"
            "<p>Single-listing · long-only · cash-funded</p></header><main>",
            '<p class="notice">Exploratory model, not validated trading performance. '
            "Opening-price fill proxy; no liquidity, corporate actions, settlement "
            "or guaranteed fills.</p>",
            "<section><h2>Run summary</h2>",
            f"<p>{escape(result.listing.symbol)} · {escape(result.dataset)} · "
            f"{escape(final.currency.code)}"
            f"<br>Fee: {result.fee.amount} per fill · Slippage: {result.slippage_bps} bps "
            f"· Order lifetime: {escape(str(result.max_wait))}</p>",
            _cards(
                [
                    ("Starting cash", str(result.initial_cash.amount)),
                    ("Final marked equity", str(final.amount)),
                    ("Net change", str((final - result.initial_cash).amount)),
                    ("Observed drawdown (amount)", str(drawdown.amount)),
                    ("Fills", str(filled)),
                    ("Rejected or expired", str(len(result.attempts) - filled)),
                ]
            ),
            "<h3>Equity relative to maximum observed equity</h3>" + chart,
            '<p class="muted">Observation order. Open positions are marked, '
            "not liquidated.</p></section>",
            "<section><h2>Execution log</h2>",
            _table(
                (
                    "Decision (UTC)",
                    "Attempt (UTC)",
                    "Target shares",
                    "Status",
                    "Fill quantity",
                    "Fill price",
                ),
                [
                    (
                        a.decision.at.isoformat(),
                        a.at.isoformat(),
                        str(a.decision.target),
                        a.status,
                        str(a.fill.quantity) if a.fill else "—",
                        str(a.fill.price.amount) if a.fill else "—",
                    )
                    for a in result.attempts
                ],
            ),
            "<p>"
            + (
                f"Unexecuted final target: {result.pending.target}"
                if result.pending
                else "No pending target."
            )
            + "</p></section>",
            "<section><h2>Equity observations</h2><details><summary>View records</summary>",
            _table(
                ("Known (UTC)", "Cash", "Shares", "Marked equity"),
                [
                    (p.at.isoformat(), str(p.cash.amount), str(p.quantity), str(p.equity.amount))
                    for p in result.points
                ],
            ),
            "</details></section>",
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", choices=["simulated", "manual"], default="simulated")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--experiment", type=Path)
    parser.add_argument("--dataset")
    parser.add_argument("--max-age-hours", type=int)
    args = parser.parse_args()
    cutoff = cast(datetime | None, args.as_of) or datetime.now(UTC)
    experiment = cast(Path | None, args.experiment)
    history = load_experiment(experiment) if experiment is not None else None
    hours = cast(int | None, args.max_age_hours)
    html = render_dashboard(
        Path("data"),
        ledger=cast(str, args.ledger),
        as_of=cutoff,
        history=history,
        dataset=cast(str | None, args.dataset),
        max_age=timedelta(hours=hours) if hours is not None else None,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = Path("artifacts") / f"dashboard-{args.ledger}-{stamp}.html"
    write_private(path, html)
    print(path)


if __name__ == "__main__":
    main()
