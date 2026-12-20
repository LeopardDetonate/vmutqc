// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import { useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Book, Entry } from './api';
import { dateLabel, message, Metric, Table } from './components';

type Result = { start: string; end: string; as_of: string; currency: string; opening: string; closing: string;
  external: string; weighted_external: string; gain: string; return_fraction: string };

export function LedgerPerformance({ book, datasets }: { book: Book; datasets: string[] }) {
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [currency, setCurrency] = useState('CAD');
  const [dataset, setDataset] = useState('');
  const [age, setAge] = useState(72);
  const [flows, setFlows] = useState<Entry[] | null>(null);
  const [cutoff, setCutoff] = useState('');
  const [classes, setClasses] = useState<Record<string, string>>({});
  const [result, setResult] = useState<Result | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const path = `portfolio/${book.ledger}/${book.id}`;
  function reset() { setFlows(null); setResult(null); setClasses({}); setError(''); setNotice(''); }
  async function refreshFlows() {
    const a = new Date(start).toISOString(), b = new Date(end).toISOString();
    if (a >= b) throw new Error('Start must precede end.');
    const data = await api<{ as_of: string; rows: Entry[] }>(`${path}/performance-flows?${new URLSearchParams({ start: a, end: b })}`);
    setFlows(data.rows); setCutoff(data.as_of);
    setClasses(Object.fromEntries(data.rows.filter(r => r.classification).map(r => [r.id, r.classification])));
  }
  async function load(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); reset(); setBusy(true);
    try { await refreshFlows(); } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function save() {
    if (!flows?.length || flows.some(row => !classes[row.id]) || !window.confirm('Save these cash movement classifications? Ledger balances will not change.')) return;
    setBusy(true); setError(''); setNotice(''); setResult(null);
    try {
      const saved = await api<{ inserted: number }>(`${path}/cash-classifications`, { as_of: cutoff, classifications: classes, confirmed: true });
      setNotice(`${saved.inserted} classification versions saved.`);
      await refreshFlows();
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function calculate() {
    if (!flows || flows.some(row => !classes[row.id])) return;
    setBusy(true); setError(''); setResult(null);
    try { setResult(await api<Result>(`${path}/performance-preview`, {
      start: new Date(start).toISOString(), end: new Date(end).toISOString(), as_of: cutoff,
      currency, dataset, max_age_hours: age,
      external_ids: flows.filter(row => classes[row.id] === 'external').map(row => row.id),
      internal_ids: flows.filter(row => classes[row.id] === 'internal').map(row => row.id),
    })); } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  return <details className="panel"><summary>Cash-flow-adjusted performance preview</summary>
    <p className="muted">Single-currency Modified Dietz estimate. Ledger balances restated using known transactions; prices must have been known at each endpoint. Classify deposits/withdrawals as external, income/expenses as internal. Previously saved classifications are prefilled for review; new labels require confirmation. No corporate-action adjustments, tax or settlement accounting.</p>
    <form className="controls" onSubmit={load} onChange={reset}><fieldset disabled={busy}>
      <label>Start (local time)<input type="datetime-local" required value={start} onChange={e => setStart(e.target.value)}/></label>
      <label>End (local time)<input type="datetime-local" required value={end} onChange={e => setEnd(e.target.value)}/></label>
      <label>Currency<select value={currency} onChange={e => setCurrency(e.target.value)}><option>CAD</option><option>USD</option></select></label>
      <label>Valuation dataset<select required value={dataset} onChange={e => setDataset(e.target.value)}><option value="">Select</option><option value="cash-only">Cash-only</option>{datasets.map(d => <option key={d}>{d}</option>)}</select></label>
      <label>Maximum mark age (h)<input type="number" required min="0" max="8760" value={age} onChange={e => setAge(Number(e.target.value))}/></label>
      <button>Load cash movements</button></fieldset></form>
    {flows && <><p>Classify every movement in the selected period. {flows.length} to review.</p>
      <Table headers={['Effective', 'Currency', 'Amount', 'Treatment']} rows={flows.map(row => [dateLabel(row.effective_at), row.currency, row.amount,
        <select aria-label={`Treatment ${row.id}`} disabled={busy} value={classes[row.id] ?? ''} onChange={e => { setClasses(prev => ({ ...prev, [row.id]: e.target.value })); setResult(null); }}><option value="">Unclassified</option><option value="external">External</option><option value="internal">Internal</option></select>])}/>
      <button disabled={busy || flows.some(row => !classes[row.id])} onClick={() => void calculate()}>{busy ? 'Working…' : 'Calculate preview'}</button> <button className="secondary" disabled={busy || !flows.length || flows.some(row => !classes[row.id])} onClick={() => void save()}>Save classifications</button></>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert" className="error">{error}</p>}
    {result && <><p>Approximate period return · {result.currency} · knowledge cutoff {dateLabel(result.as_of)}</p><div className="metrics">
      <Metric label="Modified Dietz return" value={`${(Number(result.return_fraction) * 100).toFixed(2)}%`}/><Metric label="Marked gain excluding external flows" value={result.gain}/><Metric label="Net external flows" value={result.external}/><Metric label="Opening marked equity" value={result.opening}/><Metric label="Closing marked equity" value={result.closing}/></div><p className="muted">Not time-weighted return or realized profit. Depends on complete, reconciled entries and valid marks; unavailable if marks are missing or stale.</p></>}
  </details>;
}
