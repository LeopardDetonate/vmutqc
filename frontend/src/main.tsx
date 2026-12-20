import { StrictMode, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { createRoot } from 'react-dom/client';
import { api } from './api';
import { Table, Metric, LinePlot, dateLabel, message, seriesKey, day } from './components';
import { ReconciliationView } from './reconciliation';
import { RehearsalView } from './rehearsal';
import { LedgerPerformance } from './ledgerPerformance';
import { CadReport, CurrencyView, ConsolidatedView, InformationView, PortfolioResearchView, StatementView } from './analytics';
import type { Book, CloseComparison, Entry, FxState, History, OperationsStatus, Overview, ProviderMapping, Reference, Registry, Series, Simulation, Snapshot } from './api';
import { MeanReversionView } from './meanReversion';
import { MeanSweepView } from './meanSweep';
import { SourceCatalog } from './sourceCatalog';
import { CompanyFactors } from './companyFactors';
import './style.css';

const emptyRegistry: Registry = { listings: [], watchlists: {} };
function Chart({ history }: { history: History }) {
  const values = history.bars.map(bar => bar.close);
  if (!values.length) return <p className="muted">No completed bars known at this cutoff.</p>;
  return <><div className="metrics"><Metric label="Observations" value={values.length}/>
    <Metric label="Latest raw close" value={values.at(-1)}/><Metric label="Range" value={`${Math.min(...values)} – ${Math.max(...values)}`}/></div>
    <LinePlot values={values} dates={history.bars.map(bar => bar.end)} label="Raw closing prices by observation, not total return"/>
    <p className="muted">Equally spaced observations; raw prices, not total returns. Known at {dateLabel(history.as_of)}.</p></>;
}

function CreatePortfolio({ refresh, select }: { refresh: () => Promise<void>; select: (id: string) => void }) {
  const [name, setName] = useState('');
  const [ledger, setLedger] = useState<Book['ledger']>('simulated');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  async function create(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); if (busy || !name.trim() || !window.confirm(`Create or open ${ledger} portfolio “${name.trim()}”?`)) return;
    setBusy(true); setNotice('');
    try { const book = await api<Book>(`portfolio/${ledger}`, { name: name.trim(), confirmed: true }); await refresh(); select(`${book.ledger}/${book.id}`); setNotice(`Ready: ${book.name} (${book.ledger})`); setName(''); }
    catch (err) { setNotice(message(err)); } finally { setBusy(false); }
  }
  return <section className="panel"><h2>Create or open portfolio</h2><form onSubmit={create} className="controls"><fieldset disabled={busy}>
    <label>Name<input required maxLength={80} value={name} onChange={e => setName(e.target.value)}/></label>
    <label>Ledger<select value={ledger} onChange={e => setLedger(e.target.value === 'manual' ? 'manual' : 'simulated')}><option value="simulated">Simulated</option><option value="manual">Manual (actual records)</option></select></label><button>Create / open</button></fieldset></form><p role="status">{notice}</p></section>;
}

function TransactionForm({ book, registry, onRecorded }: { book: Book; registry: Registry; onRecorded: () => Promise<void> }) {
  const [kind, setKind] = useState('cash');
  const [id, setId] = useState(() => crypto.randomUUID());
  const [at, setAt] = useState(() => new Date().toISOString());
  const [currency, setCurrency] = useState('CAD');
  const [amount, setAmount] = useState('');
  const [listing, setListing] = useState('');
  const [price, setPrice] = useState('');
  const [fee, setFee] = useState('0');
  const [busy, setBusy] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [recorded, setRecorded] = useState(false);
  const [notice, setNotice] = useState('');
  const item = registry.listings.find(r => r.listing_id === listing);
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); if (busy || recorded) return;
    const description = kind === 'cash' ? `${amount} ${currency}` : `${amount} ${item?.symbol} at ${price} ${item?.currency}, fee ${fee || '0'}`;
    if (!window.confirm(`Record ${description} in ${book.ledger} / ${book.name}, effective ${at}? This records a transaction, not an order.`)) return;
    setBusy(true); setAttempted(true); setNotice('');
    try {
      const body = { entry_id: id, effective_at: at, confirmed: true, ...(kind === 'cash' ? { amount, currency } : { listing_id: listing, quantity: amount, price, fee: fee || '0' }) };
      const result = await api<{ inserted: number }>(`portfolio/${book.ledger}/${book.id}/${kind}`, body);
      setRecorded(true); setNotice(result.inserted ? 'Transaction recorded.' : 'Exact retry: already recorded.'); await onRecorded();
    } catch (err) { setNotice(`${message(err)}. Retry the same draft if uncertain whether it was saved.`); } finally { setBusy(false); }
  }
  function reset() { if (attempted && !recorded && !window.confirm('Discard this retry identity? Check the ledger for the transaction first.')) return; setId(crypto.randomUUID()); setAt(new Date().toISOString()); setAmount(''); setPrice(''); setFee('0'); setAttempted(false); setRecorded(false); setNotice(''); }
  return <section className="panel"><h2>Record transaction · {book.name} ({book.ledger})</h2><p className="muted">Record completed transactions only. Positive cash = deposit; negative = withdrawal. Positive shares = buy; negative = sell. This does not place orders or enforce buying power.</p>
    <form onSubmit={submit} className="controls"><fieldset disabled={busy || recorded || attempted}>
      <label>Type<select value={kind} onChange={e => { setKind(e.target.value); setAmount(''); }}><option value="cash">Cash movement</option><option value="fill">Executed trade</option></select></label>
      <label>Effective time (ISO, with timezone)<input required value={at} onChange={e => setAt(e.target.value)}/></label>
      {kind === 'cash' ? <label>Currency<input required pattern="[A-Z]{3}" value={currency} onChange={e => setCurrency(e.target.value.toUpperCase())}/></label> : <label>Registered listing<select required value={listing} onChange={e => setListing(e.target.value)}><option value="">Select listing</option>{registry.listings.map(r => <option key={r.listing_id} value={r.listing_id}>{r.symbol} · {r.venue} · {r.currency}</option>)}</select></label>}
      <label>{kind === 'cash' ? 'Signed cash amount' : 'Signed share quantity'}<input required value={amount} onChange={e => setAmount(e.target.value)}/></label>
      {kind === 'fill' && <><label>Executed price ({item?.currency ?? 'listing currency'})<input required value={price} onChange={e => setPrice(e.target.value)}/></label><label>Fee<input value={fee} onChange={e => setFee(e.target.value)}/></label></>}
      </fieldset><div className="actions"><button disabled={busy || recorded || (kind === 'fill' && !listing)}>{attempted ? 'Retry same transaction' : 'Review and record'}</button><button type="button" className="secondary" disabled={busy} onClick={reset}>New draft</button></div></form>
    <p className="muted">Entry ID: {id} · If a request fails, check this ID in transaction history before resetting or reloading the page.</p><p role="status">{notice}</p>
  </section>;
}

function PortfolioView({ books, datasets, fxSources, registry, refresh }: { books: Book[]; datasets: string[]; fxSources: string[]; registry: Registry; refresh: () => Promise<void> }) {
  const [selected, setSelected] = useState('');
  const [cutoff, setCutoff] = useState('');
  const [dataset, setDataset] = useState('');
  const [age, setAge] = useState(72);
  const [fxSource, setFxSource] = useState('');
  const [fxAge, setFxAge] = useState(96);
  const [shock, setShock] = useState('');
  const [inspection, setInspection] = useState<{ key: string; snapshot: Snapshot | null; entries: Entry[]; error: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const book = books.find(item => `${item.ledger}/${item.id}` === selected);
  const key = JSON.stringify([selected, cutoff, dataset, age, fxSource, fxAge, shock]);
  const currentKey = useRef(key);
  const requestNumber = useRef(0);
  useEffect(() => { currentKey.current = key; }, [key]);
  const visible = inspection?.key === key ? inspection : null;
  const snapshot = visible?.snapshot;
  const entries = visible?.entries ?? [];
  const error = visible?.error;
  async function inspect() {
    // A write finishing after the selection changed must not refresh the old book.
    if (!book || currentKey.current !== key) return;
    const request = ++requestNumber.current;
    setBusy(true); setInspection(null);
    const path = `portfolio/${book.ledger}/${book.id}`;
    let next: Snapshot | null = null;
    let history: Entry[] = [];
    let failure = '';
    try {
      const params = new URLSearchParams();
      if (cutoff) params.set('as_of', new Date(cutoff).toISOString());
      const base = await api<Snapshot>(`${path}?${params}`);
      next = base;
      history = await api<Entry[]>(`${path}/entries?${new URLSearchParams({ as_of: base.as_of })}`);
      if (dataset) {
        const query = new URLSearchParams({ dataset, max_age_hours: String(age), as_of: base.as_of });
        if (shock !== '') query.set('shock_bps', String(Number(shock) * 100));
        if (fxSource) { query.set('fx_source', fxSource); query.set('fx_max_age_hours', String(fxAge)); }
        next = await api<Snapshot>(`${path}?${query}`);
      }
    } catch (err) { failure = message(err); }
    finally {
      if (request === requestNumber.current) {
        if (currentKey.current === key) setInspection({ key, snapshot: next, entries: history, error: failure });
        setBusy(false);
      }
    }
  }
  return <><CreatePortfolio refresh={refresh} select={id => { setSelected(id); setInspection(null); }}/><section className="panel"><h2>Portfolio inspection</h2><p className="muted">Separate books; native-currency values and optional CAD report. Not reconciled buying power.</p>
    <form onSubmit={e => { e.preventDefault(); void inspect(); }} className="controls"><fieldset disabled={busy}><label>Portfolio<select required value={selected} onChange={e => { setSelected(e.target.value); setInspection(null); }}>
      <option value="">Select book</option>{books.map(item => <option key={`${item.ledger}/${item.id}`} value={`${item.ledger}/${item.id}`}>{item.name} · {item.ledger}</option>)}</select></label>
      <label>Historical cutoff (optional, local time)<input type="datetime-local" value={cutoff} onChange={e => { setCutoff(e.target.value); setInspection(null); }}/></label>
      <label>Valuation dataset<select value={dataset} onChange={e => { setDataset(e.target.value); setInspection(null); }}><option value="">No valuation</option><option value="cash-only">Cash-only report (no holdings)</option>{datasets.map(item => <option key={item}>{item}</option>)}</select></label>
      <label>Maximum age (hours)<input type="number" min="0" max="8760" required value={age} onChange={e => { setAge(Number(e.target.value)); setInspection(null); }}/></label>
      <label>CAD report source<select value={fxSource} onChange={e => { setFxSource(e.target.value); setInspection(null); }}><option value="">Native values only</option><option value="cad-only">CAD only (no foreign rates)</option>{fxSources.map(s => <option key={s}>{s}</option>)}</select></label><label>Maximum FX age (h)<input type="number" min="0" max="8760" required value={fxAge} onChange={e => { setFxAge(Number(e.target.value)); setInspection(null); }}/></label>
      <label>What-if price change % (optional)<input type="number" min="-100" max="1000" step="1" disabled={!dataset} placeholder="e.g. -20" value={shock} onChange={e => { setShock(e.target.value); setInspection(null); }}/></label>
      <button disabled={!book}>{busy ? 'Loading…' : 'Inspect'}</button></fieldset></form>
    {error && <p role="alert" className="error">{error}</p>}
    {snapshot && <><p className="muted">As of {dateLabel(snapshot.as_of)}</p><div className="metrics">{Object.entries(snapshot.cash).map(([c, v]) => <Metric key={`cash-${c}`} label={`${c} cash`} value={v}/>)}
      {Object.entries(snapshot.valuation?.totals ?? {}).map(([c, v]) => <Metric key={`net-${c}`} label={`${c} net marked value`} value={v}/>)}
      {Object.entries(snapshot.valuation?.gross_exposure ?? {}).map(([c, v]) => <Metric key={`gross-${c}`} label={`${c} gross holdings`} value={v}/>)}</div>
      {snapshot.fx_error && <p className="error" role="alert">CAD report unavailable: {snapshot.fx_error}. Native values remain valid.</p>}{snapshot.cad_valuation && <CadReport value={snapshot.cad_valuation} labels={Object.fromEntries(snapshot.positions.map(p => [p.listing_id, `${p.symbol} · ${p.venue}`]))}/>}
      {snapshot.stress && <><h3>Hypothetical price shock: {snapshot.stress.shock_bps / 100}%</h3><p className="muted">Uniform instantaneous price change; cash and FX rates held constant. No forecast, probability, liquidity impact or real-money risk limit.</p><Table headers={['Currency', 'Stressed net value', 'Change']} rows={Object.entries(snapshot.stress.totals).map(([c, v]) => [c, v, snapshot.stress?.changes[c]])}/>{snapshot.cad_valuation?.stress && <p>Consolidated CAD: {snapshot.cad_valuation.stress.total} · Change {snapshot.cad_valuation.stress.change}</p>}</>}
      <h3>Holdings</h3><Table headers={['Symbol', 'Venue', 'Currency', 'Quantity', 'Listing UUID', 'Instrument UUID']} rows={snapshot.positions.map(p => [p.symbol, p.venue, p.currency, p.quantity, <code>{p.listing_id}</code>, <code>{p.instrument_id}</code>])}/>
      {snapshot.valuation && <><h3>Holdings exposure</h3>
      <p className="muted">Signed marked values; percentages use absolute holdings in the same currency and exclude cash. Not consolidated CAD allocations or risk limits.</p>
      <Table headers={['Listing', 'Currency', 'Marked value', 'Share of gross holdings']} rows={snapshot.valuation.exposures.map(p => [snapshot.positions.find(h => h.listing_id === p.listing_id)?.symbol ?? p.listing_id, p.currency, p.value, p.gross_percent === null ? '—' : <div className="exposure-share"><meter min={0} max={100} value={Number(p.gross_percent)}/><span>{p.gross_percent}%</span></div>])}/>
      <h3>Valuation marks</h3><Table headers={['Listing', 'Raw close', 'Bar end', 'Known at']} rows={snapshot.valuation.marks.map(m => [snapshot.positions.find(p => p.listing_id === m.listing_id)?.symbol ?? m.listing_id, m.close, dateLabel(m.end), dateLabel(m.available_at)])}/></>}
      <h3>Recorded transactions</h3><Table headers={['Effective', 'Known at', 'Type', 'Asset', 'Amount / quantity', 'Price', 'Fee', 'Currency', 'Entry ID']} rows={entries.map(e => [dateLabel(e.effective_at), dateLabel(e.available_at), e.kind, e.symbol ?? 'Cash', e.amount ?? e.quantity, e.price ?? '—', e.fee ? `${e.fee} ${e.fee_currency}` : '—', e.currency, <code>{e.id}</code>])}/></>}
  </section>{cutoff && book && <p className="muted">Clear the historical cutoff to record a new transaction.</p>}
    {book && !cutoff && <LedgerPerformance key={`${book.ledger}/${book.id}`} book={book} datasets={datasets}/>}
    {books.filter(item => item.ledger === 'simulated').map(item => <div key={`paper/${item.id}`} hidden={!!cutoff || `simulated/${item.id}` !== selected}><RehearsalView book={item} registry={registry} datasets={datasets} onRecorded={async () => { await refresh(); if (`simulated/${item.id}` === selected) await inspect(); }}/></div>)}
    {book && !cutoff && <ReconciliationView key={`${book.ledger}/${book.id}`} book={book} registry={registry}/>}
    {book && !cutoff && <StatementView key={`${book.ledger}/${book.id}`} book={book} onRecorded={async () => { await refresh(); await inspect(); }}/>}
    {books.map(item => <div key={`${item.ledger}/${item.id}`} hidden={!!cutoff || `${item.ledger}/${item.id}` !== selected}><TransactionForm book={item} registry={registry} onRecorded={async () => { await refresh(); if (`${item.ledger}/${item.id}` === selected) await inspect(); }}/></div>)}</>;
}

function ComparisonPanel({ history, series }: { history: History; series: Series[] }) {
  const [candidate, setCandidate] = useState('');
  const [threshold, setThreshold] = useState(10);
  const [result, setResult] = useState<CloseComparison | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const colon = history.dataset.indexOf(':');
  const alternatives = series.filter(s => s.listing_id === history.listing_id && colon > 0 &&
    s.dataset.indexOf(':') > 0 && s.dataset.split(':', 1)[0] !== history.dataset.split(':', 1)[0] &&
    s.dataset.slice(s.dataset.indexOf(':')) === history.dataset.slice(colon));
  async function compare(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); setBusy(true); setError(''); setResult(null);
    try {
      const { listing_id, start, end, as_of } = history;
      const query = new URLSearchParams({ reference: history.dataset, candidate, listing_id, start, end, as_of, threshold_bps: String(threshold) });
      setResult(await api<CloseComparison>(`market/compare?${query}`));
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  const rows = result?.rows ?? [];
  const missing = rows.filter(row => row.difference_bps === null);
  const flagged = rows.filter(row => row.flagged);
  const normal = rows.filter(row => row.difference_bps !== null && !row.flagged);
  const ordered = [...missing, ...flagged, ...normal];
  return <div className="comparison"><h3>Source comparison</h3><p className="muted">Compare the same listing and exact bar intervals at the selected cutoff. Matching convention labels are not proof of equivalent vendor data. No prices are merged or replaced.</p>
    {!alternatives.length ? <p className="muted">A second source with the same declared bar convention is needed. Your current source remains usable.</p> : <form onSubmit={compare}><fieldset disabled={busy}><label>Comparison dataset<select required value={candidate} onChange={e => { setCandidate(e.target.value); setResult(null); }}><option value="">Select source</option>{alternatives.map(s => <option key={s.dataset}>{s.dataset}</option>)}</select></label><label>Flag above (basis points)<input type="number" min="0" max="10000" step="1" required value={threshold} onChange={e => { setThreshold(Number(e.target.value)); setResult(null); }}/></label><button disabled={!candidate}>{busy ? 'Comparing…' : 'Compare stored prices'}</button></fieldset></form>}
    {error && <p role="alert" className="error">{error}</p>}
    {result && <><div className="metrics"><Metric label="Matched intervals" value={rows.length - missing.length}/><Metric label="Unmatched intervals" value={missing.length}/><Metric label="Flagged close differences" value={flagged.length}/></div><p className="muted">Requeried at {dateLabel(result.as_of)}. Differences are relative to {history.dataset}; unmatched intervals are not evidence of missing trading sessions. Not a frozen experiment.</p>
      <Table headers={['Bar start', 'Bar end', 'Reference close', 'Candidate close', 'Difference (bps)', 'Status', 'Reference known', 'Candidate known']} rows={ordered.slice(0, 100).map(row => [dateLabel(row.start), dateLabel(row.end), row.reference_close ?? '—', row.candidate_close ?? '—', row.difference_bps === null ? '—' : (Number.isFinite(Number(row.difference_bps)) ? Number(row.difference_bps).toPrecision(6) : row.difference_bps), row.difference_bps === null ? 'Unmatched' : row.flagged ? 'Review' : 'Within threshold', dateLabel(row.reference_known_at), dateLabel(row.candidate_known_at)])}/>
      {rows.length > 100 && <p className="muted">Showing 100 intervals, unmatched and flagged first. Narrow the date range for more detail.</p>}</>}
  </div>;
}

function WatchlistCoverage({ series, registry, mappings, filter }: { series: Series[]; registry: Registry; mappings: ProviderMapping[]; filter: string }) {
  const listings = registry.listings.filter(item => !filter || registry.watchlists[filter]?.includes(item.listing_id));
  const available = new Set(series.map(item => item.listing_id));
  const mapped = new Map(mappings.map(item => [item.listing_id, item.symbol]));
  const missing = listings.filter(item => !available.has(item.listing_id));
  if (!listings.length) return <p className="muted">Register or adopt instruments to monitor coverage.</p>;
  return <><div className="metrics"><Metric label="Registered listings in view" value={listings.length}/><Metric label="With stored prices" value={listings.length - missing.length}/><Metric label="Without stored prices" value={missing.length}/></div>
    {missing.length > 0 && <details><summary>Listings without stored prices ({missing.length})</summary><Table headers={['Listing', 'Currency', 'Alpha Vantage mapping', 'Next step']} rows={missing.map(item => [ `${item.symbol} · ${item.venue}`, item.currency, mapped.get(item.listing_id) ?? 'Not mapped', 'Download observations below'])}/></details>}</>;
}

function MarketView({ series, registry, mappings, refresh }: { series: Series[]; registry: Registry; mappings: ProviderMapping[]; refresh: () => Promise<void> }) {
  const [selected, setSelected] = useState('');
  const [start, setStart] = useState(day(-365));
  const [end, setEnd] = useState(day(1));
  const [history, setHistory] = useState<History | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [filter, setFilter] = useState('');
  const [cutoff, setCutoff] = useState('');
  const [notice, setNotice] = useState('');
  const label = (item: Series) => registry.listings.find(r => r.listing_id === item.listing_id)?.symbol ?? item.provider_symbol ?? item.listing_id;
  const match = (item: Series) => !filter || registry.watchlists[filter]?.includes(item.listing_id);
  async function load(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const item = series.find(s => seriesKey(s) === selected); if (!item) return;
    setBusy(true); setError(''); setHistory(null);
    try {
      const query = new URLSearchParams({ dataset: item.dataset, listing_id: item.listing_id,
        start: `${start}T00:00:00Z`, end: `${end}T00:00:00Z` });
      if (cutoff) query.set('as_of', new Date(cutoff).toISOString());
      setHistory(await api<History>(`history?${query}`));
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function freeze() {
    if (!history || busy || !window.confirm('Freeze the displayed observations as a local research artifact?')) return;
    setBusy(true); setNotice(''); setError('');
    try { const { dataset, listing_id, start, end, as_of, fingerprint } = history; const result = await api<{ name: string }>('experiments', { dataset, listing_id, start, end, as_of, fingerprint, confirmed: true }); setNotice(`Saved ${result.name}`); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  return <><section className="panel"><h2>Market data</h2><p className="muted">Sources remain separate. Observed time is not the same as price freshness.</p>
    <label>Watchlist filter<select value={filter} onChange={e => { setFilter(e.target.value); setSelected(''); setHistory(null); }}><option value="">All stored series</option>{Object.keys(registry.watchlists).map(name => <option key={name}>{name}</option>)}</select></label>
    <WatchlistCoverage series={series} registry={registry} mappings={mappings} filter={filter}/>
    <Table headers={['Listing', 'Provider symbol', 'Source dataset', 'Close', 'Bar end', 'Age (h)', 'Observed']} rows={series.filter(match).map(s => [label(s), s.provider_symbol ?? '—', s.dataset, s.close ?? '—', dateLabel(s.end), s.end ? ((Date.now() - Date.parse(s.end)) / 3600000).toFixed(1) : '—', dateLabel(s.observed_at)])}/>
    <form className="controls" onSubmit={load}><fieldset disabled={busy}><label>Series<select required value={selected} onChange={e => { setSelected(e.target.value); setHistory(null); }}><option value="">Select dataset and listing</option>{series.filter(match).map(s => <option key={seriesKey(s)} value={seriesKey(s)}>{label(s)} · {s.dataset}</option>)}</select></label>
      <label>From (UTC)<input type="date" required value={start} onChange={e => { setStart(e.target.value); setHistory(null); }}/></label>
      <label>End (exclusive UTC)<input type="date" required value={end} onChange={e => { setEnd(e.target.value); setHistory(null); }}/></label><label>Information cutoff (optional, local time)<input type="datetime-local" value={cutoff} onChange={e => { setCutoff(e.target.value); setHistory(null); }}/></label><button disabled={!selected}>{busy ? 'Loading…' : 'Explore'}</button></fieldset></form>
    {error && <p role="alert" className="error">{error}</p>}{history && <><Chart history={history}/><button disabled={busy || !history.bars.length} onClick={() => void freeze()}>Freeze displayed research inputs</button><ComparisonPanel key={history.fingerprint} history={history} series={series}/></>}
    <p role="status">{notice}</p>
  </section><DownloadForm registry={registry} mappings={mappings} refresh={refresh}/></>;
}

function DownloadForm({ registry, mappings, refresh }: { registry: Registry; mappings: ProviderMapping[]; refresh: () => Promise<void> }) {
  const [listing, setListing] = useState('');
  const [symbol, setSymbol] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const mapped = mappings.find(m => m.listing_id === listing);
  const effectiveSymbol = mapped?.symbol ?? symbol.trim();
  const conflicts = mappings.filter(m => m.symbol === effectiveSymbol && m.listing_id !== listing);
  const owner = conflicts.length === 1 ? registry.listings.find(r => r.listing_id === conflicts[0]?.listing_id) : undefined;
  function choose(id: string) { setListing(id); setSymbol(''); setNotice(''); }
  async function download(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (busy || !listing || !effectiveSymbol || conflicts.length || !window.confirm(`Request Alpha Vantage daily bars for ${effectiveSymbol}? This uses provider quota.`)) return;
    setBusy(true); setNotice('');
    try {
      const result = await api<{ inserted: number; observed_at: string }>('download', { provider: 'alpha-vantage', listing_id: listing, symbol: effectiveSymbol, confirmed: true });
      setNotice(`Stored ${result.inserted} observations at ${dateLabel(result.observed_at)}.`);
      await refresh();
    } catch (err) {
      setNotice(message(err));
      await refresh();
    } finally { setBusy(false); }
  }
  return <section className="panel"><h2>Download observations</h2><p className="muted">Register or adopt a listing first. Existing provider symbols are locked to their listing IDs. Alpha Vantage is the installed adapter; keys stay on the server.</p><form className="controls" onSubmit={download}><fieldset disabled={busy}>
    <label>Listing<select required value={listing} onChange={e => choose(e.target.value)}><option value="">Select registered listing</option>{registry.listings.map(r => <option key={r.listing_id} value={r.listing_id}>{r.symbol} · {r.venue} · {mappings.find(m => m.listing_id === r.listing_id)?.symbol ?? 'not mapped'}</option>)}</select></label>
    <label>Provider symbol<input required readOnly={!!mapped} value={mapped?.symbol ?? symbol} onChange={e => setSymbol(e.target.value)} placeholder="IBM or SHOP.TRT"/></label><button disabled={!listing || !effectiveSymbol || conflicts.length > 0}>{busy ? 'Downloading…' : 'Download daily bars'}</button></fieldset></form>
    {listing && conflicts.length > 0 && <div role="alert" className="error"><p>This provider symbol belongs to a different listing. No request has been sent.</p>{conflicts.map(m => <p key={m.listing_id}><code>{m.listing_id}</code></p>)}
      {owner ? <button className="secondary" disabled={busy} onClick={() => choose(owner.listing_id)}>Select existing {owner.symbol} · {owner.venue}</button> : <p>Open Registry → Existing provider mappings and adopt the matching UUID. If the exchange symbol is already registered under another ID, stop and reconcile the records; do not create or delete another listing.</p>}</div>}
    <p role="status">{notice}</p></section>;
}

function ResearchView() {
  const [files, setFiles] = useState<string[]>([]);
  const [name, setName] = useState('');
  const [history, setHistory] = useState<History | null>(null);
  const [simulation, setSimulation] = useState<Simulation | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  useEffect(() => { void api<string[]>('experiments').then(setFiles).catch(err => setError(message(err))); }, []);
  async function load() { setBusy(true); setError(''); setHistory(null); try { setHistory(await api<History>(`experiment?${new URLSearchParams({ name })}`)); } catch (err) { setError(message(err)); } finally { setBusy(false); } }
  async function run() { setBusy(true); setError(''); try { setSimulation(await api<Simulation>('simulation/demo')); } catch (err) { setError(message(err)); } finally { setBusy(false); } }
  return <><section className="panel"><h2>Frozen research inputs</h2><p className="muted">Freeze observations in Markets. Artifacts are independent of later database changes.</p><form className="controls" onSubmit={e => { e.preventDefault(); void load(); }}><fieldset disabled={busy}><label>Experiment<select value={name} onChange={e => { setName(e.target.value); setHistory(null); }}><option value="">Select experiment</option>{files.map(file => <option key={file}>{file}</option>)}</select></label><button disabled={!name}>Inspect</button></fieldset></form>{history && <><p>{history.dataset} · {history.listing_id}</p><Chart history={history}/></>}</section>
    <section className="panel"><h2>Synthetic simulation</h2><p className="muted">Deterministic demonstration only — not validated trading performance.</p><button disabled={busy} onClick={() => void run()}>Run synthetic example</button>
    {simulation && <><div className="metrics"><Metric label={`Initial cash (${simulation.currency})`} value={simulation.initial_cash}/><Metric label={`Final marked equity (${simulation.currency})`} value={simulation.points.at(-1)?.equity}/><Metric label="Simulated fills" value={simulation.attempts.filter(a => a.quantity !== null).length}/></div>
      <LinePlot values={simulation.points.map(p => Number(p.equity))} dates={simulation.points.map(p => p.at)} label="Synthetic marked equity, equally spaced observations"/>
      <Table headers={['Known at', `Equity (${simulation.currency})`]} rows={simulation.points.map(p => [dateLabel(p.at), p.equity])}/><h3>Execution attempts</h3><Table headers={['Decision', 'Attempt', 'Target', 'Status', 'Fill quantity']} rows={simulation.attempts.map(a => [dateLabel(a.decision), dateLabel(a.at), a.target, a.status, a.quantity ?? '—'])}/><p>Pending target: {simulation.pending ?? 'None'}</p></>}
    </section>{error && <p className="error" role="alert">{error}</p>}</>;
}

function RegistryView({ registry, series, mappings, refresh }: { registry: Registry; series: Series[]; mappings: ProviderMapping[]; refresh: () => Promise<void> }) {
  const blank = (): Reference => ({ listing_id: crypto.randomUUID(), instrument_id: crypto.randomUUID(), symbol: '', venue: '', currency: 'CAD', asset_class: 'equity' });
  const [draft, setDraft] = useState<Reference>(blank);
  const [confirmed, setConfirmed] = useState(false);
  const [name, setName] = useState('Core');
  const [member, setMember] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');
  const [candidates, setCandidates] = useState<Omit<Reference, 'asset_class'>[]>([]);
  useEffect(() => { void api<Omit<Reference, 'asset_class'>[]>('registry/candidates').then(setCandidates).catch(err => setError(message(err))); }, [registry]);
  const available = new Map<string, string>();
  for (const item of series) available.set(item.listing_id, `${item.provider_symbol ?? item.listing_id} · ${item.dataset}`);
  for (const item of mappings) available.set(item.listing_id, `${item.symbol} · Alpha Vantage archive`);
  const unregistered = [...available].filter(([id]) => !registry.listings.some(r => r.listing_id === id));
  function adopt(id: string) {
    const old = candidates.find(c => c.listing_id === id);
    setDraft({ ...blank(), ...(old ?? (id ? { listing_id: id } : {})) });
    setConfirmed(false);
  }
  function update<K extends keyof Reference>(key: K, value: Reference[K]) { setDraft(prev => ({ ...prev, [key]: value })); setConfirmed(false); }
  const registeredConflict = registry.listings.find(r => r.venue === draft.venue && r.symbol === draft.symbol && r.listing_id !== draft.listing_id);
  async function register(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (!confirmed || busy || registeredConflict) return;
    setBusy(true); setNotice(''); setError('');
    try { await api<Reference>('registry', { ...draft, confirmed: true }); setDraft(blank()); setConfirmed(false); setNotice('Listing registered.'); await refresh(); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function membership(list: string, id: string, included: boolean) {
    if (busy || !id || !list.trim()) return;
    if (!window.confirm(`${included ? 'Add to' : 'Remove from'} watchlist “${list}”?`)) return;
    setBusy(true); setError(''); setNotice('');
    try { await api('watchlist', { name: list.trim(), listing_id: id, included, confirmed: true }); await refresh(); setNotice('Watchlist updated.'); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  return <><section className="panel"><h2>Instrument registry</h2><p className="muted">Manually verified current reference metadata. Reuse existing IDs; no ticker-history or automatic matching.</p>
    <label>Search registered listings<input value={search} onChange={e => setSearch(e.target.value)} placeholder="Symbol, exchange or currency"/></label>
    <Table headers={['Symbol', 'Venue', 'Type', 'Currency', 'Listing ID']} rows={registry.listings.filter(r => `${r.symbol} ${r.venue} ${r.currency}`.toLowerCase().includes(search.toLowerCase())).map(r => [r.symbol, r.venue, r.asset_class, r.currency, <code>{r.listing_id}</code>])}/>
    <h3>Existing provider mappings</h3><p className="muted">Archived Alpha Vantage identities, even when no price rows are available. Adopt the exact listing UUID using the form below. A different registered ID cannot reuse the same provider symbol.</p>
    <Table headers={['Provider symbol', 'Registered listing', 'Listing ID']} rows={mappings.map(m => {
      const record = registry.listings.find(r => r.listing_id === m.listing_id);
      return [m.symbol, record ? `${record.symbol} · ${record.venue}` : 'Not registered — adopt', <code>{m.listing_id}</code>];
    })}/>
    <details><summary>Register a listing or adopt existing data</summary><form className="controls" onSubmit={register}><fieldset disabled={busy}>
      <label>Adopt an existing listing<select value={candidates.some(c => c.listing_id === draft.listing_id) || unregistered.some(([id]) => id === draft.listing_id) ? draft.listing_id : ''} onChange={e => adopt(e.target.value)}><option value="">New listing</option>{candidates.map(c => <option key={c.listing_id} value={c.listing_id}>{c.symbol} · {c.venue} · ledger record</option>)}{unregistered.filter(([id]) => !candidates.some(c => c.listing_id === id)).map(([id, label]) => <option key={id} value={id}>{label} · {id.slice(0, 8)}</option>)}</select></label>
      <label>Exchange symbol<input required maxLength={32} value={draft.symbol} onChange={e => update('symbol', e.target.value.toUpperCase())}/></label>
      <label>Venue MIC<input required pattern="[A-Z0-9]{4}" value={draft.venue} onChange={e => update('venue', e.target.value.toUpperCase())} placeholder="XTSE / XNYS"/></label>
      <label>Currency<input required pattern="[A-Z]{3}" value={draft.currency} onChange={e => update('currency', e.target.value.toUpperCase())}/></label>
      <label>Asset class<select value={draft.asset_class} onChange={e => update('asset_class', e.target.value === 'etf' ? 'etf' : 'equity')}><option value="equity">Equity</option><option value="etf">ETF</option></select></label>
      <p className="muted">Listing ID: <code>{draft.listing_id}</code></p>
      <details><summary>Advanced identifiers</summary><label>Listing UUID<input required value={draft.listing_id} onChange={e => update('listing_id', e.target.value)}/></label>
      <label>Instrument UUID<input required value={draft.instrument_id} onChange={e => update('instrument_id', e.target.value)}/></label></details>
      <label className="confirm"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)}/> I verified the identifiers, venue and currency.</label><button disabled={!confirmed || !!registeredConflict}>Register</button>{registeredConflict && <p role="alert" className="error">This venue and symbol already use listing <code>{registeredConflict.listing_id}</code>. Reconcile these IDs before adopting; no records will be changed.</p>}</fieldset></form></details>
  </section><section className="panel"><h2>Watchlists</h2><p className="muted">Membership is separate from portfolio holdings. Empty watchlists disappear; no financial records are removed.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); void membership(name, member, true); }}><fieldset disabled={busy}><label>Watchlist name<input required maxLength={80} value={name} onChange={e => setName(e.target.value)}/></label>
      <label>Listing<select required value={member} onChange={e => setMember(e.target.value)}><option value="">Select registered listing</option>{registry.listings.map(r => <option key={r.listing_id} value={r.listing_id}>{r.symbol} · {r.venue}</option>)}</select></label><button disabled={!member}>Add</button></fieldset></form>
    {Object.entries(registry.watchlists).map(([list, ids]) => <div key={list}><h3>{list}</h3><Table headers={['Listing', 'Action']} rows={ids.map(id => [registry.listings.find(r => r.listing_id === id)?.symbol ?? id, <button key={id} className="secondary" disabled={busy} onClick={() => void membership(list, id, false)}>Remove</button>])}/></div>)}
    {error && <p role="alert" className="error">{error}</p>}{notice && <p role="status">{notice}</p>}
  </section></>;
}

function OperationsView({ registry, refresh }: { registry: Registry; refresh: () => Promise<void> }) {
  const [status, setStatus] = useState<OperationsStatus | null>(null);
  const [scheduleDraft, setScheduleDraft] = useState<string | null>(null);
  const watchlist = scheduleDraft ?? status?.watchlist ?? '';
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  async function load() {
    try { setStatus(await api<OperationsStatus>('operations')); setError(''); }
    catch (err) { setError(message(err)); }
  }
  useEffect(() => {
    let active = true;
    async function poll() {
      try { const result = await api<OperationsStatus>('operations'); if (active) { setStatus(result); setError(''); } }
      catch (err) { if (active) setError(message(err)); }
    }
    void poll(); const timer = window.setInterval(() => void poll(), 15000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  async function schedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (busy) return;
    if (!window.confirm(watchlist ? `Enable daily acquisition for “${watchlist}”?` : 'Pause scheduled acquisition?')) return;
    setBusy(true); setError(''); setNotice('');
    try { await api('operations/schedule', { watchlist, confirmed: true }); setNotice('Schedule saved.'); await load(); setScheduleDraft(null); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function publicSchedule(source: string, enabled: boolean) {
    if (busy || !window.confirm(`${enabled ? 'Enable' : 'Pause'} public source ${source}?`)) return;
    setBusy(true); setError(''); setNotice('');
    try { await api('operations/public-schedule', { source, enabled, confirmed: true }); await load(); setNotice('Public source schedule saved.'); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function backup() {
    if (busy || !window.confirm('Create a private local backup?')) return;
    setBusy(true); setError(''); setNotice('');
    try { const result = await api<{ name: string | null }>('operations/backup', { confirmed: true }); setNotice(result.name ? `Created ${result.name}.` : 'No data to back up.'); await load(); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  return <><section className="panel"><h2>Background acquisition</h2><p className="muted">Only explicitly selected, previously mapped listings. No trading actions. Worker runs independently of this page.</p>
    {status && <><div className="metrics"><Metric label="Local requests · rolling 24h" value={`${status.used} / ${status.limit}`}/><Metric label="Mapped watchlist members" value={`${status.mapped} / ${status.members}`}/><Metric label="Configured schedule" value={status.watchlist || 'Paused'}/></div>
      <p>Last worker heartbeat: {dateLabel(status.heartbeat)} · {status.status}{(!status.heartbeat || Date.parse(status.as_of) - Date.parse(status.heartbeat) > 300000) && " · no recent heartbeat"}</p><p className="muted">API key in server environment: {status.key_configured ? 'configured' : 'not configured'}; worker has its own environment. Local quota excludes external requests and requests before this update.</p></>}
    <form className="controls" onSubmit={schedule}><fieldset disabled={busy}><label>Schedule selection<select value={watchlist} onChange={e => setScheduleDraft(e.target.value)}><option value="">Pause acquisition</option>{Object.keys(registry.watchlists).map(name => <option key={name}>{name}</option>)}</select></label><button>Save schedule</button></fieldset></form>
    <p className="muted">Run the local worker once from the project root: <code>uv run --env-file .env python -m quant_platform.worker</code>. Keep it running. Each mapped listing is attempted at most once per rolling 24 hours by the worker; manual requests share the quota. Failed requests trigger a one-hour scheduled cooldown.</p>
    <button className="secondary" disabled={busy} onClick={() => { void load(); void refresh(); }}>Refresh workspace data</button>
  </section><section className="panel"><h2>Public information sources</h2><p className="muted">Paused initially. Bank of Canada sources are free and independent of the Alpha Vantage budget. Manual refreshes share the same local cooldown. Polling requires a running worker.</p><Table headers={['Source', 'Interval', 'Last attempt', 'Status', 'Schedule']} rows={(status?.public_sources ?? []).map(s => [s.source, `${s.interval_minutes} min`, dateLabel(s.attempt), s.status, <button className="secondary" disabled={busy} onClick={() => void publicSchedule(s.source, !s.enabled)}>{s.enabled ? 'Pause' : 'Enable'}</button>])}/></section><section className="panel"><h2>Acquisition history</h2><Table headers={['Time (UTC)', 'Provider', 'Listing', 'Status', 'Versions inserted']} rows={(status?.requests ?? []).map(r => [dateLabel(r.started_at), r.provider, registry.listings.find(l => l.listing_id === r.listing_id)?.symbol ?? r.listing_id, r.status, r.inserted ?? '—'])}/><p className="muted">Reserved records may indicate an in-flight or interrupted request. Failed attempts still consume quota. Last 50 attempts.</p></section>
  <section className="panel"><h2>Local backups</h2><p>{status?.backup_status}</p><p className="muted">Private SQLite snapshots, raw archives and frozen research inputs. Database integrity is checked individually; this is not a globally consistent or off-device backup. No automatic deletion.</p><button disabled={busy} onClick={() => void backup()}>Back up now</button><Table headers={['Latest backup folders · data/backups/']} rows={(status?.backups ?? []).slice(0, 10).map(name => [name])}/></section>
  {error && <p className="error" role="alert">{error}</p>}{notice && <p role="status">{notice}</p>}</>;
}

const sections = ['Overview', 'Portfolios', 'Markets', 'Currencies', 'Registry', 'Sources', 'Intelligence', 'Companies', 'Research', 'Operations'] as const;
type Section = typeof sections[number];
function initialSection(): Section { const saved = localStorage.getItem('quant-section'); return sections.find(s => s === saved) ?? 'Overview'; }
function ResearchWorkspace() {
  const [tab, setTab] = useState('Portfolio research');
  const tabs = ['Portfolio research', 'Stored experiments', 'Basket sweep', 'Single ETF'];
  return <><div className="button-row tabs" aria-label="Research views">{tabs.map(t => <button key={t} className={t === tab ? '' : 'secondary'} aria-pressed={t === tab} onClick={() => setTab(t)}>{t}</button>)}</div>
    {tab === 'Basket sweep' && <MeanSweepView/>}{tab === 'Single ETF' && <MeanReversionView/>}{tab === 'Portfolio research' && <PortfolioResearchView/>}{tab === 'Stored experiments' && <ResearchView/>}</>;
}
function App() {
  const [section, setSection] = useState<Section>(initialSection);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [series, setSeries] = useState<Series[]>([]);
  const [registry, setRegistry] = useState<Registry>(emptyRegistry);
  const [mappings, setMappings] = useState<ProviderMapping[]>([]);
  const [fxSources, setFxSources] = useState<string[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const refreshNumber = useRef(0);
  async function refresh() {
    const request = ++refreshNumber.current;
    setBusy(true); setError('');
    try {
      const [o, m, r, aliases, fx] = await Promise.all([api<Overview>('overview'), api<Series[]>('market'), api<Registry>('registry'), api<ProviderMapping[]>('provider-mappings/alpha-vantage'), api<FxState>('fx')]);
      if (request === refreshNumber.current) { setOverview(o); setSeries(m); setRegistry(r); setMappings(aliases); setFxSources(fx.sources); }
    } catch (err) { if (request === refreshNumber.current) setError(message(err)); }
    finally { if (request === refreshNumber.current) setBusy(false); }
  }
  useEffect(() => { void refresh(); }, []);
  function navigate(value: Section) { setSection(value); localStorage.setItem('quant-section', value); }
  return <div className="shell"><aside><div className="brand">QUANT<span>Portfolio workspace</span></div><nav aria-label="Workspace">{sections.map(s => <button key={s} className={s === section ? 'active' : ''} aria-current={s === section ? 'page' : undefined} onClick={() => navigate(s)}>{s}</button>)}</nav><p className="muted">Local · React workspace</p><details><summary>Legacy fallback</summary><a href="http://127.0.0.1:8501" target="_blank" rel="noreferrer">Streamlit (start separately)</a></details></aside>
    <main><header><div><p className="eyebrow">QUANTITATIVE PORTFOLIO MANAGEMENT</p><h1>{section}</h1></div><button className="secondary" disabled={busy} onClick={() => void refresh()}>{busy ? 'Refreshing…' : 'Refresh inventory'}</button></header>
      {error && <p className="error" role="alert">Unable to refresh: {error}. Check the local API terminal. Previously loaded data, if any, may be stale.</p>}
      {!overview && !error && section !== 'Research' && section !== 'Sources' && <p>Connecting to local API…</p>}
      {section === 'Research' && <ResearchWorkspace/>}
      {section === 'Sources' && <SourceCatalog registry={registry}/>}
      {overview && <><p className="muted">Inventory observed at {dateLabel(overview.as_of)} · no live orders</p>
        {section === 'Overview' && <><div className="metrics"><Metric label="Portfolios" value={overview.portfolios.length}/><Metric label="Stored series" value={overview.series_count}/><Metric label="Registered listings" value={registry.listings.length}/><Metric label="Watchlists" value={Object.keys(registry.watchlists).length}/></div>
          <section className="panel"><h2>Start here · research readiness</h2><p>Register a small equity research universe, explicitly verify objective sources, then check acquired facts in Companies. Nothing is enabled by opening the workspace. Raw market closes are not total-return training labels; a working interface is not evidence of an investment edge.</p><div className="button-row"><button onClick={() => navigate('Sources')}>Set up objective data</button><button className="secondary" onClick={() => navigate('Registry')}>Review registry</button><button className="secondary" onClick={() => navigate('Companies')}>Inspect companies</button><button className="secondary" onClick={() => navigate('Operations')}>Check operations</button><button className="secondary" onClick={() => navigate('Research')}>Research tools</button></div><Table headers={['Portfolio', 'Ledger']} rows={overview.portfolios.map(b => [b.name, b.ledger])}/></section></>}
        <div hidden={section !== 'Portfolios'}><PortfolioView books={overview.portfolios} datasets={[...new Set(series.map(s => s.dataset))]} fxSources={fxSources} registry={registry} refresh={refresh}/><ConsolidatedView books={overview.portfolios} datasets={[...new Set(series.map(s => s.dataset))]} sources={fxSources}/></div>
        {section === 'Markets' && <MarketView series={series} registry={registry} mappings={mappings} refresh={refresh}/>}
        {section === 'Registry' && <RegistryView series={series} registry={registry} mappings={mappings} refresh={refresh}/>}
        {section === 'Currencies' && <CurrencyView sources={fxSources} refresh={refresh}/>}
        {section === 'Intelligence' && <InformationView registry={registry}/>}
        {section === 'Companies' && <CompanyFactors registry={registry}/>}
        {section === 'Operations' && <OperationsView registry={registry} refresh={refresh}/>}</>}
    </main></div>;
}

createRoot(document.getElementById('root')!).render(<StrictMode><App/></StrictMode>);
