# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Local interactive workspace; financial operations stay in shared modules."""

import csv
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from uuid import UUID, uuid4

import streamlit as st

from quant_platform.data.alpha_vantage import DATASET as AV_DATASET
from quant_platform.data.alpha_vantage import AlphaVantage
from quant_platform.data.bars import BarStore
from quant_platform.data.imports import import_daily, provider_mappings
from quant_platform.data.portfolios import Portfolio, PortfolioStore
from quant_platform.data.valuation import stored_valuation
from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money
from quant_platform.domain.portfolio import CashDividend, CashMovement, Fill
from quant_platform.experiments import load_experiment, save_experiment
from quant_platform.research import PriceHistory, price_history
from quant_platform.simulation_demo import demo_simulation

DATA = Path("data")
ARTIFACTS = Path("artifacts")


def refresh_after_write(message: str) -> None:
    """Refresh at a new cutoff, then show feedback on the next render."""
    st.session_state["write-notice"] = message
    st.rerun()


def information_cutoff(text: str, now: datetime) -> datetime:
    cutoff = utc_timestamp(datetime.fromisoformat(text)) if text else now
    if cutoff > now:
        raise ValueError("Select an information cutoff no later than now")
    return cutoff


def provider_symbol(dataset: str, listing_id: ListingId) -> str:
    """Use existing archive metadata for display, not financial identity."""
    source = dataset.split(":", 1)[0]
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", source):
        path = DATA / "raw" / source / str(listing_id) / "symbol.txt"
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    return str(listing_id)


def market_store() -> BarStore | None:
    path = DATA / "market.sqlite"
    return BarStore(path, read_only=True) if path.is_file() else None


def show_history(history: PriceHistory) -> None:
    st.caption(f"{history.dataset} · {history.listing_id} · known at {history.as_of.isoformat()}")
    # Streamlit's table/chart signatures contain Unknown from optional third-party
    # dataframe types. Keep strict typing elsewhere; suppress only that diagnostic.
    if not history.bars:
        st.info("No completed observations within this interval and cutoff.")
        return
    first, last = history.bars[0], history.bars[-1]
    columns = st.columns(3)
    columns[0].metric("Observations", len(history.bars))
    columns[1].metric("Latest raw close", f"{last.close:g}")
    change = f"{last.close / first.close - 1:.2%}" if len(history.bars) > 1 else "—"
    columns[2].metric("Raw price change", change)
    st.line_chart(  # pyright: ignore[reportUnknownMemberType]
        {
            "Bar end (UTC)": [bar.end for bar in history.bars],
            "Raw close": [bar.close for bar in history.bars],
        },
        x="Bar end (UTC)",
        y="Raw close",
    )
    st.dataframe(  # pyright: ignore[reportUnknownMemberType]
        [
            {
                "End (UTC)": bar.end.isoformat(),
                "Known (UTC)": bar.available_at.isoformat(),
                "Open": bar.open,
                "High": bar.high,
                "Low": bar.low,
                "Close": bar.close,
                "Volume": bar.volume,
            }
            for bar in reversed(history.bars)
        ],
        hide_index=True,
    )
    st.caption("Raw prices, not total returns or validated performance.")


def portfolios(now: datetime) -> None:
    st.header("Portfolios")
    ledger = st.radio("Ledger", ["simulated", "manual"], horizontal=True)
    path = DATA / f"{ledger}-portfolios.sqlite"
    st.caption("Trade-date records, not broker-reconciled balances or buying power.")
    with st.expander("Create portfolio"):
        with st.form("create-book"):
            name = st.text_input("Portfolio name")
            create = st.form_submit_button("Create portfolio")
        if create:
            PortfolioStore(path).create(name.strip())
            refresh_after_write(f"Portfolio {name.strip()} created.")
    if not path.is_file():
        st.info("No portfolio ledger yet. Create a portfolio to begin.")
        return
    store = PortfolioStore(path, read_only=True)
    books = store.portfolios()
    if not books:
        st.info("No portfolios in this ledger.")
        return
    book = st.selectbox(
        "Portfolio", books, format_func=lambda item: item.name, key=f"{ledger}-book"
    )
    cutoff_text = st.text_input("As-of (ISO UTC; blank = now)")
    cutoff = information_cutoff(cutoff_text, now)
    snap = store.snapshot(book.portfolio_id, as_of=cutoff)
    st.caption(f"Portfolio snapshot: {cutoff.isoformat()}")
    if cutoff_text:
        st.info("Historical inspection mode. Clear the cutoff to record new transactions.")
    st.subheader("Cash and positions")
    if snap.cash:
        columns = st.columns(min(len(snap.cash), 4))
        amounts = sorted(snap.cash.items(), key=lambda pair: pair[0].code)
        for i, (currency, money) in enumerate(amounts):
            columns[i % len(columns)].metric(f"{currency.code} cash", str(money.amount))
    else:
        st.info("No cash entries at this cutoff.")
    st.metric("Open positions", len(snap.positions))
    if not snap.positions:
        st.info("No open positions at this cutoff.")
    st.dataframe(  # pyright: ignore[reportUnknownMemberType]
        [
            {
                "Symbol": listing.symbol,
                "Venue": listing.venue_mic,
                "Currency": listing.currency.code,
                "Quantity": str(snap.positions[id_]),
                "Listing ID": str(id_),
            }
            for id_, listing in snap.listings.items()
        ],
        hide_index=True,
    )
    market = market_store()
    datasets = sorted({item[0] for item in market.catalog(as_of=cutoff)}) if market else []
    st.subheader("Marked value")
    dataset = st.selectbox("Valuation dataset", datasets, index=None)
    age = st.number_input("Maximum price age (hours)", min_value=0, max_value=8760, value=72)
    if dataset is None:
        st.info("Select a dataset explicitly to enable native-currency valuation.")
    else:
        try:
            totals, marks = stored_valuation(
                snap, market, dataset=dataset, as_of=cutoff, max_age=timedelta(hours=age)
            )
        except (ValueError, DecimalException) as exc:
            st.warning(f"Valuation unavailable: {exc}")
        else:
            for currency, amount in sorted(totals.items(), key=lambda pair: pair[0].code):
                st.metric(f"{currency.code} marked value", str(amount.amount))
            if marks:
                with st.expander("Prices used for valuation"):
                    st.dataframe(  # pyright: ignore[reportUnknownMemberType]
                        [
                            {
                                "Symbol": snap.listings[id_].symbol,
                                "Currency": snap.listings[id_].currency.code,
                                "Raw close": mark.close,
                                "Bar end (UTC)": mark.end.isoformat(),
                                "Known (UTC)": mark.available_at.isoformat(),
                                "Age (hours)": (cutoff - mark.end).total_seconds() / 3600,
                            }
                            for id_, mark in marks.items()
                        ],
                        hide_index=True,
                    )
    with st.expander("Ledger history"):
        st.dataframe(  # pyright: ignore[reportUnknownMemberType]
            [
                {
                    "Effective (UTC)": item.effective_at.isoformat(),
                    "Known (UTC)": item.available_at.isoformat(),
                    "Entry": str(item.entry),
                }
                for item in store.entries(book.portfolio_id, as_of=cutoff)
            ],
            hide_index=True,
        )
    if not cutoff_text:
        st.subheader("Record transaction")
        st.caption(
            "Record existing transactions only, not orders. Start a new draft for each event."
        )
        entry_form(path, book, ledger, now)


def entry_form(path: Path, book: Portfolio, ledger: str, now: datetime) -> None:
    key = f"{ledger}-{book.portfolio_id}"
    id_key, time_key = f"{key}-entry-id", f"{key}-effective"
    draft_key = f"{key}-draft"
    if st.button("Start new transaction", key=f"{key}-new") or draft_key not in st.session_state:
        st.session_state[id_key] = str(uuid4())
        st.session_state[time_key] = now.isoformat()
        st.session_state[draft_key] = str(uuid4())
        st.session_state[f"{key}-instrument"] = str(uuid4())
    draft = str(st.session_state[draft_key])
    if st.session_state.get(f"{key}-recorded") == draft:
        st.info("This draft was recorded. Start a new transaction to record another event.")
        return
    kind = st.radio("Transaction type", ["Cash", "Fill"], horizontal=True, key=f"{key}-kind")
    listing: Listing | None = None
    if kind == "Fill":
        latest = PortfolioStore(path, read_only=True).entries(book.portfolio_id, as_of=now)
        known = {
            item.entry.listing.listing_id: item.entry.listing
            for item in latest
            if isinstance(item.entry, (Fill, CashDividend))
        }
        listing = st.selectbox(
            "Existing listing (or enter new details)",
            list(known.values()),
            index=None,
            format_func=lambda item: (
                f"{item.symbol} · {item.venue_mic} · {item.currency.code} · {item.listing_id}"
            ),
        )
    market_listing: ListingId | None = None
    if kind == "Fill" and listing is None:
        market = market_store()
        choices = (
            {id_: provider_symbol(dataset, id_) for dataset, id_, _ in market.catalog(as_of=now)}
            if market
            else {}
        )
        market_listing = st.selectbox(
            "Existing market data listing (optional)",
            list(choices),
            index=None,
            format_func=lambda item: f"{choices[item]} · {item}",
        )
    with st.form(f"{key}-record-{kind}-{draft}"):
        entry_id = st.text_input(
            "Transaction UUID (keep for retries)", value=str(st.session_state[id_key])
        )
        effective = st.text_input(
            "Effective timestamp (ISO UTC)", value=str(st.session_state[time_key])
        )
        amount = st.text_input(
            "Signed cash amount (+ deposit / − withdrawal)"
            if kind == "Cash"
            else "Signed share quantity (+ buy / − sell)"
        )
        if kind == "Fill" and listing is None:
            listing_id = st.text_input(
                "Listing UUID (reuse market data ID)",
                value=str(market_listing) if market_listing is not None else draft,
                disabled=market_listing is not None,
            )
            # Separate stable identity; change this to reuse an existing instrument UUID.
            instrument_id = st.text_input(
                "Instrument UUID", value=str(st.session_state[f"{key}-instrument"])
            )
            symbol = st.text_input("Symbol")
            venue = st.text_input("Venue MIC (e.g. XTSE, XNYS)")
        else:
            listing_id = instrument_id = symbol = venue = ""
        if listing is None:
            currency = st.text_input("Currency", value="CAD" if kind == "Cash" else "")
        else:
            currency = listing.currency.code
            st.caption(f"Listing currency: {currency}")
        price = st.text_input("Executed price") if kind == "Fill" else ""
        fee = st.text_input("Fee (same currency; blank = none)") if kind == "Fill" else ""
        confirmed = st.checkbox(f"Confirm recording in {ledger} / {book.name}")
        submit = st.form_submit_button("Record transaction")
    if not submit:
        return
    if not confirmed:
        st.warning("Confirm the target ledger and portfolio before recording.")
        return
    id_ = UUID(entry_id)
    ccy = Currency(currency.strip().upper())
    quantity = Decimal(amount)
    if kind == "Cash":
        if not quantity:
            raise ValueError("Cash movement must be nonzero")
        entry = CashMovement(id_, Money(quantity, ccy))
    else:
        chosen = listing or Listing(
            market_listing if market_listing is not None else ListingId(UUID(listing_id)),
            InstrumentId(UUID(instrument_id)),
            symbol.strip(),
            venue.strip().upper(),
            ccy,
        )
        entry = Fill(
            id_,
            chosen,
            quantity,
            Money(Decimal(price), ccy),
            Money(Decimal(fee), ccy) if fee else None,
        )
    inserted = PortfolioStore(path).record(
        book.portfolio_id, entry, datetime.fromisoformat(effective)
    )
    st.session_state[f"{key}-recorded"] = draft
    refresh_after_write("Transaction recorded." if inserted else "Transaction already recorded.")


def market_data(now: datetime) -> None:
    st.header("Market data and research")
    market = market_store()
    catalog = market.catalog(as_of=now) if market else []
    rows: list[dict[str, str]] = []
    if market is not None:
        for dataset, id_, at in catalog:
            latest = market.latest(dataset, id_, as_of=now)
            rows.append(
                {
                    "Dataset": dataset,
                    "Symbol / ID": provider_symbol(dataset, id_),
                    "Listing ID": str(id_),
                    "Last observed (UTC)": at.isoformat(),
                    "Raw close": str(latest.close) if latest else "—",
                    "Bar age (hours)": f"{(now - latest.end).total_seconds() / 3600:.1f}"
                    if latest
                    else "—",
                }
            )
    if not rows:
        st.info("No market observations yet. Download a series below to get started.")
    else:
        st.metric("Available price series", len(rows))
        st.dataframe(rows, hide_index=True)  # pyright: ignore[reportUnknownMemberType]
    series = st.selectbox(
        "Price series",
        [(dataset, id_) for dataset, id_, _ in catalog],
        index=None,
        format_func=lambda item: f"{provider_symbol(*item)} · {item[0]}",
    )
    if market is not None and series is not None:
        dataset, listing_id = series
        cutoff_text = st.text_input("Information cutoff (ISO UTC; blank = now)")
        cutoff = information_cutoff(cutoff_text, now)
        days = st.number_input("History window (days)", min_value=1, max_value=3650, value=365)
        history = price_history(
            market,
            dataset,
            listing_id,
            start=cutoff - timedelta(days=days),
            end=cutoff,
            as_of=cutoff,
        )
        show_history(history)
        if st.button("Freeze research inputs", disabled=not history.bars):
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            save_experiment(ARTIFACTS / f"experiment-{stamp}.json", history)
            st.success(f"Frozen research artifact saved: experiment-{stamp}.json")
    with st.expander("Download daily observations"):
        st.caption("Provider requests are explicit; existing listing IDs must be reused.")
        provider = st.selectbox("Provider", ["Alpha Vantage"])
        choices = {id_: provider_symbol(dataset, id_) for dataset, id_, _ in catalog}
        # Also offer identities archived before a failed database write.
        choices.update(provider_mappings(DATA, AlphaVantage.name))
        existing = st.selectbox(
            "Reuse existing listing (or enter a new UUID)",
            list(choices),
            index=None,
            format_func=lambda item: f"{choices[item]} · {item}",
        )
        if st.button("Generate new listing UUID") or "download-id" not in st.session_state:
            st.session_state["download-id"] = str(uuid4())
        default_id = str(existing) if existing is not None else str(st.session_state["download-id"])
        default_symbol = provider_symbol(AV_DATASET, existing) if existing is not None else ""
        if default_symbol == str(existing):
            default_symbol = ""
        with st.form("daily-download"):
            symbol = st.text_input("Provider symbol (e.g. IBM or SHOP.TRT)", value=default_symbol)
            listing_text = st.text_input(
                "Stable listing UUID", value=default_id, disabled=existing is not None
            )
            submit = st.form_submit_button("Download daily bars")
        if submit and provider == "Alpha Vantage":
            api_key = os.environ.get("ALPHA_VANTAGE_API_KEY")
            if not api_key:
                st.warning("Load ALPHA_VANTAGE_API_KEY through the local .env file before launch.")
                return
            id_ = existing if existing is not None else ListingId(UUID(listing_text))
            DATA.mkdir(mode=0o700, exist_ok=True)
            try:
                count, observed = import_daily(
                    AlphaVantage(api_key), symbol.strip(), id_, DATA / "market.sqlite"
                )
            except (ValueError, RuntimeError, csv.Error, OSError, sqlite3.Error):
                st.error(
                    "Import failed. Check provider access, quota, and symbol. "
                    "Reuse the existing listing ID for a previously mapped symbol."
                )
            else:
                refresh_after_write(f"Stored {count} observations at {observed.isoformat()}.")


def research_runs() -> None:
    st.header("Frozen research and simulation")
    files = sorted(
        set(ARTIFACTS.glob("experiment-*.json")) | set((ARTIFACTS / "experiments").glob("*.json")),
        reverse=True,
    )
    if not files:
        st.info("No frozen experiments. Freeze a series from Market data to begin.")
    selected = st.selectbox(
        "Frozen experiment", files, index=None, format_func=lambda path: path.name
    )
    if selected is not None:
        try:
            history = load_experiment(selected)
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            st.error("Cannot load this frozen experiment. Check its format and contents.")
        else:
            show_history(history)
    st.subheader("Synthetic simulation")
    st.warning("Synthetic demonstration only. Not validated trading performance.")
    if st.button("Run synthetic example"):
        st.session_state["show-simulation"] = True
    if st.session_state.get("show-simulation") is True:
        result = demo_simulation()
        final = result.points[-1].equity
        columns = st.columns(3)
        columns[0].metric(f"Initial cash ({final.currency.code})", str(result.initial_cash.amount))
        columns[1].metric(f"Final equity ({final.currency.code})", str(final.amount))
        columns[2].metric("Simulated fills", sum(item.fill is not None for item in result.attempts))
        st.caption(f"Pending target: {result.pending.target if result.pending else 'None'}")
        st.line_chart(  # pyright: ignore[reportUnknownMemberType]
            {
                "Known (UTC)": [p.at for p in result.points],
                "Marked equity": [float(p.equity.amount) for p in result.points],
            },
            x="Known (UTC)",
            y="Marked equity",
        )
        st.dataframe(  # pyright: ignore[reportUnknownMemberType]
            [
                {
                    "Decision": item.decision.at.isoformat(),
                    "Attempt": item.at.isoformat(),
                    "Target": str(item.decision.target),
                    "Status": item.status,
                    "Fill quantity": str(item.fill.quantity) if item.fill else "—",
                }
                for item in result.attempts
            ],
            hide_index=True,
        )


def main() -> None:
    st.set_page_config(page_title="Quant Platform", layout="wide")
    st.title("Quant Platform")
    st.caption("Local research and portfolio workspace · no live orders")
    if "write-notice" in st.session_state:
        st.success(str(st.session_state["write-notice"]))
        del st.session_state["write-notice"]
    page = st.sidebar.radio("Workspace", ["Portfolios", "Market data", "Research"])
    st.sidebar.button("Refresh view")
    st.sidebar.caption("Manual records ≠ broker balances · synthetic results ≠ validated returns")
    now = datetime.now(UTC)
    st.sidebar.caption(f"Snapshot: {now.isoformat()}")
    try:
        if page == "Portfolios":
            portfolios(now)
        elif page == "Market data":
            market_data(now)
        else:
            research_runs()
    except (ValueError, DecimalException, sqlite3.Error, OSError, OverflowError) as exc:
        st.error(str(exc))


if __name__ == "__main__":
    main()
