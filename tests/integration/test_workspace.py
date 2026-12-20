"""Exercise the real Streamlit interface when its runtime is available."""

from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src/quant_platform/workspace.py"


def test_workspace_views_are_safe_on_empty_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.chdir(tmp_path)
    app = testing.AppTest.from_file(str(APP)).run()
    assert not app.exception
    assert not (tmp_path / "data").exists()
    for page in ("Market data", "Research"):
        app.sidebar.radio[0].set_value(page).run()
        assert not app.exception
        assert not (tmp_path / "data").exists()
    next(button for button in app.button if button.label == "Run synthetic example").click().run()
    assert not app.exception
    assert app.metric
    assert not (tmp_path / "data").exists()


def test_workspace_cash_confirmation_refresh_and_historical_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from quant_platform.data.portfolios import PortfolioStore
    from quant_platform.domain.money import Currency

    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.chdir(tmp_path)
    app = testing.AppTest.from_file(str(APP)).run()
    next(w for w in app.text_input if w.label == "Portfolio name").set_value("Demo")
    next(w for w in app.button if w.label == "Create portfolio").click().run()
    assert not app.exception
    assert app.selectbox[0].value.name == "Demo"
    amount = "Signed cash amount (+ deposit / − withdrawal)"
    next(w for w in app.text_input if w.label == amount).set_value("100")
    next(w for w in app.button if w.label == "Record transaction").click().run()
    assert app.warning
    path = tmp_path / "data" / "simulated-portfolios.sqlite"
    store = PortfolioStore(path, read_only=True)
    book = store.portfolios()[0]
    assert not store.entries(book.portfolio_id, as_of=datetime.now(UTC))
    next(w for w in app.text_input if w.label == amount).set_value("100")
    next(w for w in app.checkbox if w.label.startswith("Confirm recording")).check()
    next(w for w in app.button if w.label == "Record transaction").click().run()
    assert not app.exception
    assert any(w.label == "CAD cash" and w.value == "100" for w in app.metric)
    next(w for w in app.sidebar.button if w.label == "Refresh view").click().run()
    assert not any(w.label == "Record transaction" for w in app.button)
    assert store.snapshot(book.portfolio_id, as_of=datetime.now(UTC)).cash[
        Currency("CAD")
    ].amount == Decimal(100)
    assert len(store.entries(book.portfolio_id, as_of=datetime.now(UTC))) == 1
    next(w for w in app.button if w.label == "Start new transaction").click().run()
    assert any(w.label == "Record transaction" for w in app.button)
    cutoff = next(w for w in app.text_input if w.label.startswith("As-of"))
    cutoff.set_value("2020-01-01T00:00:00Z").run()
    assert not app.exception
    assert not any(w.label == "Record transaction" for w in app.button)


def test_workspace_market_download_and_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from quant_platform.data import alpha_vantage
    from quant_platform.data.bars import BarStore
    from quant_platform.experiments import load_experiment

    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-key")
    now = datetime.now(UTC)
    day = (now - timedelta(days=3)).date().isoformat()
    payload = f"timestamp,open,high,low,close,volume\n{day},10,12,9,11,100\n"

    def download(symbol: str, api_key: str) -> tuple[str, datetime]:
        assert symbol == "ABC"
        assert api_key == "test-key"
        return payload, now

    monkeypatch.setattr(alpha_vantage, "download_daily", download)
    app = testing.AppTest.from_file(str(APP)).run()
    app.sidebar.radio[0].set_value("Market data").run()
    next(w for w in app.text_input if w.label.startswith("Provider symbol")).set_value("ABC")
    next(w for w in app.button if w.label == "Download daily bars").click().run()
    assert not app.exception
    store = BarStore(tmp_path / "data" / "market.sqlite", read_only=True)
    dataset, listing, _ = store.catalog(as_of=datetime.now(UTC))[0]
    assert any(w.label == "Available price series" and w.value == "1" for w in app.metric)
    next(w for w in app.selectbox if w.label == "Price series").set_value((dataset, listing)).run()
    assert not app.exception
    next(w for w in app.button if w.label == "Freeze research inputs").click().run()
    assert not app.exception
    artifact = next((tmp_path / "artifacts").glob("experiment-*.json"))
    assert load_experiment(artifact).bars[0].close == 11
    app.sidebar.radio[0].set_value("Research").run()
    next(w for w in app.selectbox if w.label == "Frozen experiment").set_value(
        Path("artifacts") / artifact.name
    ).run()
    assert not app.exception
    assert any(w.label == "Latest raw close" and w.value == "11" for w in app.metric)
