// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import { useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Book, Registry } from './api';
import { Table, Metric, dateLabel, message } from './components';

type RiskState = { cash: string; equity: string; positions: Record<string, string>; breaches: string[] };
type Preview = { fingerprint: string; as_of: string; dataset: string; currency: string; before: RiskState; after: RiskState;
  limits_passed: boolean; fills: { listing_id: string; symbol: string; quantity: string; price: string; fee: string }[];
  marks: { listing_id: string; close: number; end: string; available_at: string }[] };

type AllocationRequest = { dataset: string; currency: string; changes: { listing_id: string; quantity: string }[];
  fee: string; slippage_bps: number; max_age_hours: number; max_position_bps: number; min_cash_bps: number };
type PaperDraft = { id: string; request: AllocationRequest; fingerprint: string; rationale: string; confirmed: true };
type Receipt = Preview & { id: string; rationale: string; entry_ids: string[]; mode: string };

export function RehearsalView({ book, registry, datasets, onRecorded }: { book: Book; registry: Registry; datasets: string[]; onRecorded: () => Promise<void> }) {
  const [dataset, setDataset] = useState('');
  const [currency, setCurrency] = useState('CAD');
  const [changes, setChanges] = useState([{ listing_id: '', quantity: '' }]);
  const [fee, setFee] = useState('0');
  const [slippage, setSlippage] = useState(5);
  const [age, setAge] = useState(72);
  const [maxPosition, setMaxPosition] = useState(50);
  const [minCash, setMinCash] = useState(10);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Preview | null>(null);
  const [error, setError] = useState('');
  const [rationale, setRationale] = useState('');
  const [draft, setDraft] = useState<PaperDraft | null>(null);
  const [receipts, setReceipts] = useState<Receipt[] | null>(null);
  const [notice, setNotice] = useState('');
  const request: AllocationRequest = { dataset, currency, changes, fee, slippage_bps: slippage,
    max_age_hours: age, max_position_bps: maxPosition * 100, min_cash_bps: minCash * 100 };
  const labels = Object.fromEntries(registry.listings.map(l => [l.listing_id, `${l.symbol} · ${l.venue}`]));
  const label = (id: string) => labels[id] ?? id;
  const available = registry.listings.filter(l => l.currency === currency);
  function update(index: number, field: 'listing_id' | 'quantity', value: string) {
    setChanges(rows => rows.map((row, i) => i === index ? { ...row, [field]: value } : row));
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (draft || busy) return; setBusy(true); setResult(null); setError(''); setNotice('');
    try {
      setResult(await api<Preview>(`rehearsal/${book.id}`, request));
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function history() {
    setReceipts(await api<Receipt[]>(`paper/${book.id}`));
  }
  async function record() {
    if (busy || !result?.limits_passed) return;
    if (!draft && (!rationale.trim() || !window.confirm('Record modeled-close fills in this simulated book? These are not market executions.'))) return;
    const pending: PaperDraft = draft ?? { id: crypto.randomUUID(), request, fingerprint: result.fingerprint, rationale, confirmed: true };
    setDraft(pending); setBusy(true); setError(''); setNotice('');
    try {
      const saved = await api<Receipt>(`paper/${book.id}`, pending);
      setDraft(null); setResult(null); setRationale('');
      setNotice(`Recorded hypothetical decision ${saved.id}.`);
      try { await history(); await onRecorded(); } catch (err) { setError(`Recorded, but refresh failed: ${message(err)}`); }
    } catch (err) { setError(`${message(err)}. Retry with the same decision ID, or inspect history before discarding.`); }
    finally { setBusy(false); }
  }
  return <details className="panel"><summary>Allocation rehearsal and paper journal · simulated only</summary>
    <p className="muted">Test proposed changes against hypothetical limits at the selected known closes, with adverse slippage and fees. Preview is read-only. You may explicitly record modeled-close fills in this simulated book; this is not forward execution, a live quote, or an approved real-money limit. Single-currency books only.</p>
    <form className="controls" onSubmit={submit} onChange={() => { setResult(null); setError(''); }}>
      <fieldset disabled={busy || !!draft}>
        <label>Dataset<select required value={dataset} onChange={e => setDataset(e.target.value)}><option value="">Select</option>{datasets.map(d => <option key={d}>{d}</option>)}</select></label>
        <label>Book currency<select value={currency} onChange={e => { setCurrency(e.target.value); setChanges([{ listing_id: '', quantity: '' }]); }}><option>CAD</option><option>USD</option></select></label>
        <label>Maximum mark age (h)<input required type="number" min="0" max="8760" value={age} onChange={e => setAge(Number(e.target.value))}/></label>
        <label>Fee per change<input required type="text" inputMode="decimal" value={fee} onChange={e => setFee(e.target.value)}/></label>
        <label>Slippage (bps)<input required type="number" min="0" max="9999" value={slippage} onChange={e => setSlippage(Number(e.target.value))}/></label>
        <label>Max holding / net equity (%)<input required type="number" min="0" max="100" value={maxPosition} onChange={e => setMaxPosition(Number(e.target.value))}/></label>
        <label>Min cash / net equity (%)<input required type="number" min="0" max="100" value={minCash} onChange={e => setMinCash(Number(e.target.value))}/></label>
        <div className="full-width"><h3>Proposed signed share changes</h3>{changes.map((row, index) => <div className="actions" key={index}>
          <label>Listing<select required value={row.listing_id} onChange={e => update(index, 'listing_id', e.target.value)}><option value="">Select</option>{available.map(l => <option key={l.listing_id} value={l.listing_id}>{label(l.listing_id)}</option>)}</select></label>
          <label>Shares (+buy / −sell)<input required inputMode="decimal" value={row.quantity} onChange={e => update(index, 'quantity', e.target.value)}/></label>
          <button type="button" className="secondary" disabled={changes.length === 1} onClick={() => { setChanges(rows => rows.filter((_, i) => i !== index)); setResult(null); }}>Remove</button></div>)}
          <button type="button" className="secondary" disabled={changes.length >= 50} onClick={() => { setChanges(rows => [...rows, { listing_id: '', quantity: '' }]); setResult(null); }}>Add change</button></div>
        <button>{busy ? 'Checking…' : 'Preview risk'}</button>
      </fieldset>
    </form>
    {error && <p className="error" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {result && <><p role="status">{result.limits_passed ? 'Passes hypothetical limits' : 'Hypothetical limits breached'} · {dateLabel(result.as_of)} · {result.currency} · {result.dataset}</p>
      <div className="metrics"><Metric label="Current marked equity" value={result.before.equity}/><Metric label="Projected marked equity" value={result.after.equity}/><Metric label="Projected cash" value={result.after.cash}/></div>
      <p>Current breaches: {result.before.breaches.join('; ') || 'None'}</p><p>Projected breaches: {result.after.breaches.join('; ') || 'None'}</p>
      <Table headers={['Listing', 'Current value', 'Projected value']} rows={[...new Set([...Object.keys(result.before.positions), ...Object.keys(result.after.positions)])].map(id => [label(id), result.before.positions[id] ?? '0', result.after.positions[id] ?? '0'])}/>
      <h3>Hypothetical fills (not executed)</h3><Table headers={['Listing', 'Shares', 'Modeled price', 'Fee']} rows={result.fills.map(f => [f.symbol, f.quantity, f.price, f.fee])}/>
      <h3>Input marks</h3><Table headers={['Listing', 'Close', 'Bar end', 'Known at']} rows={result.marks.map(m => [label(m.listing_id), m.close, dateLabel(m.end), dateLabel(m.available_at)])}/>
      {result.limits_passed && <div><label>Decision rationale (required)<textarea maxLength={2000} disabled={busy || !!draft} value={rationale} onChange={e => setRationale(e.target.value)}/></label>
        <div className="button-row"><button disabled={busy || !rationale.trim()} onClick={() => void record()}>{draft ? 'Retry same decision' : 'Record hypothetical fills'}</button>{draft && <button className="secondary" disabled={busy} onClick={() => { if (window.confirm('Inspect the journal and ledger before discarding this retry. Discard draft?')) { setDraft(null); setResult(null); setError(''); } }}>Discard retry</button>}</div></div>}</>}
    <h3>Paper decision journal</h3><button className="secondary" disabled={busy} onClick={async () => { setBusy(true); try { await history(); } catch (err) { setError(message(err)); } finally { setBusy(false); } }}>Load recent receipts</button>
    {receipts && <><p className="muted">Latest 100 recorded decisions. Prices are modeled from known closes, not actual or prospective fills.</p><Table headers={['Recorded', 'Rationale', 'Dataset', 'Changes', 'Decision ID']} rows={receipts.map(r => [dateLabel(r.as_of), r.rationale, r.dataset, r.fills.map(f => `${f.symbol}: ${f.quantity} @ ${f.price}`).join('; '), <code>{r.id}</code>])}/></>}
  </details>;
}
