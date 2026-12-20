// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import { useEffect, useState } from 'react';
import { api } from './api';
import { day, LinePlot, message, Metric, Table } from './components';

type Config = { windows: number[]; weights: number[]; entry_z: number; max_hold: number };
type Metrics = { total_return: number; passive_return: number; max_drawdown: number; passive_drawdown: number; annualized_return: number; annualized_passive: number; invested_fraction: number; exposure_matched_return: number; closed_trades: number; open_positions: number; forecast_samples: number; forecast_days_mae: number | null; forecast_return_mae: number | null; forecast_profit_brier: number | null; excess_log_growth_per_year: number };
type Preset = { symbols: string[]; start: string; end: string; split: string; windows: number[]; thresholds: number[]; holds: number[]; cost_bps: number; hurdle: number; min_samples: number; weighted: boolean; reference_z: number; reference_hold: number };
type Result = { study: { symbols: string[]; split: string; development_start: string; development_end: string; rows: { parameters: Config; development: Metrics }[]; reference: Config; development_baskets: Record<string, Metrics>; later: { dates: string[]; equity: number[]; benchmark: number[]; exposure_benchmark: number[]; metrics: Metrics; funds: Record<string, Metrics> } }; retrieved_at: Record<string, string>; expires_on: string | null };
const pct = (value: number) => `${(value * 100).toFixed(2)}%`;
const cells = (m: Metrics) => [pct(m.total_return), pct(m.passive_return), pct(m.max_drawdown), pct(m.invested_fraction), m.closed_trades];
const params = (p: Config) => `${p.windows.join('/')} · ${p.weights.length ? p.weights.join(':') : 'equal'} · Z ${p.entry_z} · ${p.max_hold}d`;
const initial: Preset = { symbols: ['SPY', 'VTI', 'ITOT'], start: day(-1780), end: day(-2), split: day(-700), windows: [5, 20, 60], thresholds: [1, 1.5, 2], holds: [5, 10, 20], cost_bps: 5, hurdle: 0.05, min_samples: 10, weighted: true, reference_z: 1.5, reference_hold: 10 };
export function MeanSweepView() {
  const [config, setConfig] = useState<Preset>(initial);
  const [windows, setWindows] = useState('5,20,60');
  const [thresholds, setThresholds] = useState('1,1.5,2');
  const [holds, setHolds] = useState('5,10,20');
  const [entitled, setEntitled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [result, setResult] = useState<Result | null>(null);
  const [showAll, setShowAll] = useState(false);
  const change = <K extends keyof Preset>(key: K, value: Preset[K]) => setConfig(c => ({ ...c, [key]: value }));
  async function preset() { setBusy(true); setNotice(''); try { const p = await api<Preset>('research/mean-sweep/preset'); setConfig(p); setWindows(p.windows.join(',')); setThresholds(p.thresholds.join(',')); setHolds(p.holds.join(',')); setResult(null); setEntitled(false); } catch (err) { setNotice(message(err)); } finally { setBusy(false); } }
  async function run() { if (busy || !entitled) return; setBusy(true); setNotice(''); setResult(null); setEntitled(false); try { setResult(await api<Result>('research/mean-sweep', { ...config, windows: windows.split(',').map(Number), thresholds: thresholds.split(',').map(Number), holds: holds.split(',').map(Number), confirmed: true })); } catch (err) { setNotice(message(err)); } finally { setBusy(false); } }
  useEffect(() => {
    if (!result?.expires_on) return;
    const expiry = result.expires_on;
    const check = () => { if (new Date().toISOString().slice(0, 10) >= expiry) { setResult(null); setNotice('Temporary research entitlement ended.'); } };
    check(); const timer = window.setInterval(check, 1000); return () => window.clearInterval(timer);
  }, [result?.expires_on]);
  const study = result?.study; const later = study?.later; const m = later?.metrics;
  return <section className="panel"><h2>ETF basket and parameter sweep</h2><p>Equal initial USD sleeves, no shared cash or rebalancing. Broad funds overlap substantially. Sweep the earlier period only; evaluate one predeclared reference on the later period. Previously inspected dates are not unseen. No provider data or results are saved.</p>
    <button className="secondary" disabled={busy} onClick={() => void preset()}>Load experiment 002</button>
    <form className="controls" onSubmit={e => { e.preventDefault(); void run(); }}><fieldset disabled={busy}>
      <div className="check-group"><span>ETF sleeves</span>{['SPY', 'IVV', 'VOO', 'VTI', 'ITOT', 'SCHB'].map(s => <label className="confirm" key={s}><input type="checkbox" checked={config.symbols.includes(s)} onChange={e => change('symbols', e.target.checked ? [...config.symbols, s] : config.symbols.filter(x => x !== s))}/>{s}</label>)}</div>
      {(['start', 'end', 'split'] as const).map(key => <label key={key}>{key === 'split' ? 'Later evaluation begins' : key}<input required type="date" value={config[key]} onChange={e => change(key, e.target.value)}/></label>)}
      <label>Mean windows<input required value={windows} onChange={e => setWindows(e.target.value)}/></label><label>Entry thresholds<input required value={thresholds} onChange={e => setThresholds(e.target.value)}/></label><label>Holding limits<input required value={holds} onChange={e => setHolds(e.target.value)}/></label>
      <label className="confirm"><input type="checkbox" checked={config.weighted} onChange={e => change('weighted', e.target.checked)}/> Include short/long tilted mean weights</label>
      <label>Reference entry Z<input type="number" min="0.1" max="5" step="0.1" value={config.reference_z} onChange={e => change('reference_z', Number(e.target.value))}/></label><label>Reference holding sessions<input type="number" min="1" max="252" value={config.reference_hold} onChange={e => change('reference_hold', Number(e.target.value))}/></label>
      <label>Cost per side (bps)<input type="number" min="0" max="999" step="0.1" value={config.cost_bps} onChange={e => change('cost_bps', Number(e.target.value))}/></label><label>Hurdle (%)<input type="number" min="0" max="100" step="0.1" value={config.hurdle * 100} onChange={e => change('hurdle', Number(e.target.value) / 100)}/></label><label>Minimum forecast observations<input type="number" min="1" max="1000" value={config.min_samples} onChange={e => change('min_samples', Number(e.target.value))}/></label>
      <label className="confirm"><input type="checkbox" checked={entitled} onChange={e => setEntitled(e.target.checked)}/> Confirm active Massive data entitlement; {config.symbols.length * 3} historical requests</label><button disabled={!entitled || !config.symbols.length || busy}>{busy ? 'Running study…' : 'Run bounded sweep'}</button>
    </fieldset></form>{notice && <p role="alert" className="notice">{notice}</p>}
    {study && later && m && <><h3>Later evaluation — fixed reference only</h3><p>{params(study.reference)} · {later.dates[0]} to {later.dates.at(-1)}</p><div className="metrics"><Metric label="Strategy return" value={pct(m.total_return)}/><Metric label="Passive return" value={pct(m.passive_return)}/><Metric label="Maximum drawdown" value={pct(m.max_drawdown)}/><Metric label="Mean sleeve time invested" value={pct(m.invested_fraction)}/><Metric label="Resolved trades" value={m.closed_trades}/><Metric label="Forecast samples" value={m.forecast_samples}/><Metric label="Duration MAE (days)" value={m.forecast_days_mae?.toFixed(1) ?? '—'}/><Metric label="Return MAE" value={m.forecast_return_mae === null ? '—' : pct(m.forecast_return_mae)}/><Metric label="Profit Brier score" value={m.forecast_profit_brier?.toFixed(3) ?? '—'}/><Metric label="Ex-post exposure diagnostic" value={pct(m.exposure_matched_return)}/></div>
      <LinePlot values={later.equity} comparison={later.benchmark} dates={later.dates} label="Fixed strategy versus passive equity"/><p className="muted">Solid strategy; dashed passive. Exposure diagnostic uses realized allocation and is not a precommitted benchmark.</p>
      <Table headers={['ETF', 'Return', 'Passive', 'Drawdown', 'Invested', 'Trades']} rows={Object.entries(later.funds).map(([symbol, value]) => [symbol, ...cells(value)])}/>
      <h3>Development combinations — fixed reference</h3><Table headers={['Sleeves', 'Return', 'Passive', 'Drawdown', 'Invested', 'Trades']} rows={Object.entries(study.development_baskets).map(([symbol, value]) => [symbol, ...cells(value)])}/>
      <h3>Development sweep ({study.rows.length} configurations)</h3><p>{study.development_start} to {study.development_end}. Ranked by annualized excess log growth over the fixed hurdle, not later returns. Multiple testing and correlated funds limit inference.</p><button className="secondary" onClick={() => setShowAll(v => !v)}>{showAll ? 'Show top 15' : 'Show all configurations'}</button><Table headers={['Configuration', 'Return', 'Passive', 'Drawdown', 'Invested', 'Trades', 'Annual log excess']} rows={(showAll ? study.rows : study.rows.slice(0, 15)).map(r => [params(r.parameters), ...cells(r.development), pct(r.development.excess_log_growth_per_year)])}/></>}
  </section>;
}
