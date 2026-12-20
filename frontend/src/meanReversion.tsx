// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import { day, LinePlot, message, Metric, Table } from './components';

type Forecast = { samples: number; mean_sessions: number; mean_days: number; mean_return: number;
  probability_profit: number; probability_reversion: number; discounted_return: number;
  median_days: number; log_excess_bps_per_day: number };
type Preset = { symbol: string; start: string; end: string; split: string; windows: number[];
  entry_z: number; max_hold: number; cost_bps: number; hurdle: number; min_samples: number };
type Period = { start: string; end: string; strategy_return: number; benchmark_return: number;
  max_drawdown: number; benchmark_drawdown: number; invested_fraction: number; closed_trades: number };
type Run = { source: string; observed_at: string; expires_on: string | null; symbol: string; split: string | null; parameters: { windows: number[]; entry_z: number; max_hold: number; cost_bps: number; hurdle: number; min_samples: number };
  comparisons: { windows: number[]; development: Period; holdout: Period }[];
  result: { observations: number; start: string; end: string; trades: { entry: string; exit: string;
    sessions: number; days: number; net_return: number; reason: string; forecast: Forecast | null; signal_z: number | null; conditional_forecast: Forecast | null }[];
    open_position: boolean; pending: string | null; strategy_return: number; benchmark_return: number;
    max_drawdown: number; benchmark_drawdown: number; invested_fraction: number;
    latest_z: number | null; forecast: Forecast | null; conditional_forecast: Forecast | null; equity: number[]; benchmark: number[]; dates: string[] } };
const percent = (value: number) => `${(100 * value).toFixed(2)}%`;

export function MeanReversionView() {
  const [symbol, setSymbol] = useState('SPY');
  const [start, setStart] = useState(day(-1780));
  const [end, setEnd] = useState(day(-2));
  const [windows, setWindows] = useState('5,20,60');
  const [split, setSplit] = useState(day(-700));
  const [minimum, setMinimum] = useState(10);
  const [entitled, setEntitled] = useState(false);
  const [z, setZ] = useState(1.5);
  const [hold, setHold] = useState(10);
  const [cost, setCost] = useState(5);
  const [hurdle, setHurdle] = useState(5);
  const [run, setRun] = useState<Run | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!run?.expires_on) return;
    const expiry = run.expires_on;
    const check = () => { if (day() >= expiry) setRun(null); };
    check(); const id = window.setInterval(check, 10_000);
    return () => window.clearInterval(id);
  }, [run]);
  async function loadPreset() {
    if (busy) return;
    setBusy(true); setError(''); setRun(null);
    try {
      const p = await api<Preset>('research/mean-reversion/preset');
      setSymbol(p.symbol); setStart(p.start); setEnd(p.end); setSplit(p.split);
      setWindows(p.windows.join(',')); setZ(p.entry_z); setHold(p.max_hold);
      setCost(p.cost_bps); setHurdle(100 * p.hurdle); setMinimum(p.min_samples);
      setEntitled(false);
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); if (busy || !entitled) return;
    setBusy(true); setError(''); setRun(null); setEntitled(false);
    try {
      setRun(await api<Run>('research/mean-reversion', { symbol, start, end,
        windows: windows.split(',').map(w => Number(w.trim())), entry_z: z, max_hold: hold,
        cost_bps: cost, hurdle: hurdle / 100, min_samples: minimum, split: split || null, confirmed: true }));
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  const result = run?.result;
  const forecast = result?.forecast;
  return <section className="panel"><h2>Multi-mean ETF research · Massive</h2>
    <p>Temporary retrospective research. No provider observations or results are saved to disk by this workflow. Use only data covered by your active personal entitlement. This is not a point-in-time validated simulation.</p>
    <button type="button" className="secondary" disabled={busy} onClick={() => void loadPreset()}>Load first experiment</button>
    <form className="controls" onSubmit={submit}><fieldset disabled={busy}>
      <label>Verified US broad-market ETF<select value={symbol} onChange={e => setSymbol(e.target.value)}>{['SPY', 'IVV', 'VOO', 'VTI', 'ITOT', 'SCHB'].map(s => <option key={s}>{s}</option>)}</select></label>
      <label>From (warmup included)<input required type="date" value={start} onChange={e => setStart(e.target.value)}/></label>
      <label>Through<input required type="date" value={end} onChange={e => setEnd(e.target.value)}/></label>
      <label>Holdout starts (blank = exploratory only)<input type="date" value={split} onChange={e => setSplit(e.target.value)}/></label>
      <label>Mean windows (sessions)<input required value={windows} onChange={e => setWindows(e.target.value)}/></label>
      <label>Entry composite Z ≤ −<input required type="number" min="0.1" max="5" step="0.1" value={z} onChange={e => setZ(Number(e.target.value))}/></label>
      <label>Maximum holding sessions<input required type="number" min="1" max="252" value={hold} onChange={e => setHold(Number(e.target.value))}/></label>
      <label>One-way cost (bps)<input required type="number" min="0" max="999" step="0.1" value={cost} onChange={e => setCost(Number(e.target.value))}/></label>
      <label>Annual opportunity hurdle (%)<input required type="number" min="0" max="100" step="0.1" value={hurdle} onChange={e => setHurdle(Number(e.target.value))}/></label>
      <label>Minimum forecast samples<input required type="number" min="1" max="1000" value={minimum} onChange={e => setMinimum(Number(e.target.value))}/></label>
      <label className="confirm"><input type="checkbox" checked={entitled} onChange={e => setEntitled(e.target.checked)}/> I confirm my current Massive entitlement permits this history and use.</label>
      <button disabled={!entitled}>{busy ? 'Fetching and evaluating…' : 'Run experiment'}</button></fieldset></form>
    <p className="muted">Each run requests raw daily bars, cash distributions and splits. Split histories and missing expected US exchange sessions are rejected. Confirmed completed signals use the next observed open proxy. Dividends accrue but are not reinvested or spendable. Cash earns zero; the hurdle discounts trade outcomes only.</p>
    {error && <p role="alert" className="error">{error}</p>}
    {run && result && <><h3>{run.symbol} · {result.start} to {result.end}</h3><p className="muted">{result.observations} supplied observations including warmup and any development history. Retrieved {run.observed_at}. USD, hypothetical normalized initial capital, no actual orders. End positions marked to close, not forced sold.</p><p className="muted">Run parameters: {run.parameters.windows.join("/")} windows · Z ≤ −{run.parameters.entry_z} · {run.parameters.max_hold} sessions · {run.parameters.cost_bps} bps one-way · {percent(run.parameters.hurdle)} hurdle.</p>
      {run.comparisons.length > 0 && <><h3>Fixed-window comparison</h3><p className="muted">Each period starts in cash, uses the same first eligible date across variants and has its own passive benchmark. Holdout forecasts start with resolved development trades, then update only on later completed trades. Do not tune using holdout results.</p><Table headers={['Windows', 'Period', 'Dates', 'Strategy', 'Passive', 'Drawdown', 'Trades', 'Invested']} rows={run.comparisons.flatMap(c => (['development', 'holdout'] as const).map(period => { const p = c[period]; return [c.windows.join('/'), period, `${p.start} – ${p.end}`, percent(p.strategy_return), percent(p.benchmark_return), percent(p.max_drawdown), p.closed_trades, percent(p.invested_fraction)]; }))}/><h3>Selected multi-mean holdout</h3></>}
      <div className="metrics"><Metric label="Strategy return" value={percent(result.strategy_return)}/><Metric label="Passive return" value={percent(result.benchmark_return)}/><Metric label="Strategy drawdown" value={percent(result.max_drawdown)}/><Metric label="Passive drawdown" value={percent(result.benchmark_drawdown)}/><Metric label="Time invested" value={percent(result.invested_fraction)}/><Metric label="Closed trades" value={result.trades.length}/></div>
      <h3>Equity comparison</h3><p className="muted">Solid: strategy · Dashed: buy and hold</p><LinePlot values={result.equity} comparison={result.benchmark} dates={result.dates} label="Hypothetical normalized strategy and benchmark equity on a common axis"/>
      <p>Latest composite Z: {result.latest_z?.toFixed(2) ?? 'Unavailable'} · Open position: {result.open_position ? 'yes' : 'no'} · Pending: {result.pending ?? 'none'}</p>
      <h3>Empirical outlook for a qualifying entry</h3><p className="muted">Unconditional estimates from completed trades under this configuration, including losses and timeouts. Not an individualized forecast. Earlier entry estimates use only outcomes resolved before their signal.</p>
      {forecast ? <div className="metrics"><Metric label="Resolved samples" value={forecast.samples}/><Metric label="Expected holding sessions" value={forecast.mean_sessions.toFixed(1)}/><Metric label="Expected calendar days" value={forecast.mean_days.toFixed(1)}/><Metric label="Mean net return" value={percent(forecast.mean_return)}/><Metric label="Positive outcomes" value={percent(forecast.probability_profit)}/><Metric label="Mean exits" value={percent(forecast.probability_reversion)}/><Metric label="Discounted excess return" value={percent(forecast.discounted_return)}/><Metric label="Median calendar days" value={forecast.median_days.toFixed(1)}/><Metric label="Excess log growth / capital-day" value={`${forecast.log_excess_bps_per_day.toFixed(2)} bps`}/></div> : <p>Insufficient resolved trades (minimum {run.parameters.min_samples}); no estimate.</p>}
      <h3>Severity-conditioned outlook</h3><p className="muted">Fixed groups: qualifying signals at or below −2, and qualifying signals above −2. No estimate unless the current signal qualifies and enough matching trades have resolved. Capital-day log growth is a descriptive rate, not a portfolio return forecast.</p>
      {result.conditional_forecast ? <div className="metrics"><Metric label="Matching samples" value={result.conditional_forecast.samples}/><Metric label="Expected days" value={result.conditional_forecast.mean_days.toFixed(1)}/><Metric label="Mean net return" value={percent(result.conditional_forecast.mean_return)}/><Metric label="Discounted return" value={percent(result.conditional_forecast.discounted_return)}/><Metric label="Excess log growth / capital-day" value={`${result.conditional_forecast.log_excess_bps_per_day.toFixed(2)} bps`}/></div> : <p>No sufficiently supported conditional estimate for the latest signal.</p>}
      <h3>Closed trades and estimates at entry</h3><Table headers={['Entry', 'Exit', 'Sessions', 'Net return', 'Exit reason', 'Predicted days', 'Predicted discounted return', 'Signal Z', 'Conditional days']} rows={result.trades.map(t => [t.entry, t.exit, t.sessions, percent(t.net_return), t.reason, t.forecast?.mean_days.toFixed(1) ?? '—', t.forecast ? percent(t.forecast.discounted_return) : '—', t.signal_z?.toFixed(2) ?? '—', t.conditional_forecast?.mean_days.toFixed(1) ?? '—'])}/>
      <button className="secondary" onClick={() => setRun(null)}>Clear temporary results</button></>}
  </section>;
}
