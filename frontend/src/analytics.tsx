// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Book, CadValue, FxState, Information, InformationState, PortfolioSummary, Registry, ResearchRun } from './api';
import { Table, Metric, LinePlot, dateLabel, message } from './components';

const percent = (value: string) => `${(Number(value) * 100).toFixed(2)}%`;
const amounts = (values: Record<string, string>) => Object.entries(values).map(([c, v]) => `${v} ${c}`).join(' · ') || '—';

export function CadReport({ value, labels = {} }: { value: CadValue; labels?: Record<string, string> }) {
  return <><div className="metrics"><Metric label="CAD net marked value (indicative)" value={value.total}/><Metric label="CAD gross marked holdings" value={value.gross_holdings}/></div>
    <p className="muted">FX source: {value.source}. Not an executable exchange rate, tax value or reconciled buying power.</p>
    <Table headers={['Currency', 'CAD per unit', 'Observation date/time', 'Known at']} rows={value.rates.map(r => [r.currency, r.rate, dateLabel(r.at), dateLabel(r.available_at)])}/><p className="muted">Gross shares exclude cash and do not net positions across books.</p><Table headers={['Holding', 'CAD marked value', 'Share of gross holdings']} rows={value.holdings.map(h => [labels[h.key] ?? h.key, h.value, h.gross_percent === null ? '—' : `${h.gross_percent}%`])}/></>;
}

export function CurrencyView({ sources, refresh }: { sources: string[]; refresh: () => Promise<void> }) {
  const [source, setSource] = useState('');
  const [name, setName] = useState('');
  const [currency, setCurrency] = useState('USD');
  const [rate, setRate] = useState('');
  const [at, setAt] = useState(() => new Date().toISOString());
  const [state, setState] = useState<FxState | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  async function load(selected: string) {
    setState(await api<FxState>(`fx?${new URLSearchParams({ source: selected })}`));
  }
  async function download() {
    if (busy || !window.confirm('Fetch recent Bank of Canada daily average USD/CAD rates?')) return;
    setBusy(true); setNotice('');
    try { const result = await api<{ source: string; inserted: number }>('fx/bank-of-canada', { confirmed: true });
      setSource(result.source); await load(result.source); await refresh(); setNotice(`Stored ${result.inserted} rate observations.`); }
    catch (err) { setNotice(message(err)); } finally { setBusy(false); }
  }
  async function record(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (busy || !window.confirm(`Record ${rate} CAD per ${currency} from ${name}?`)) return;
    setBusy(true); setNotice('');
    try { const row = await api<{ source: string }>('fx', { source: name, currency, rate, at, confirmed: true });
      setSource(row.source); await load(row.source); await refresh(); setRate(''); setNotice('Rate recorded.'); }
    catch (err) { setNotice(message(err)); } finally { setBusy(false); }
  }
  return <><section className="panel"><h2>Exchange-rate data</h2><p>USD/CAD from Bank of Canada Valet is a daily average, not a real-time quote. Availability is recorded on receipt; observation dates use a conservative start-of-day timestamp. Free, no key required.</p>
    <button disabled={busy} onClick={() => void download()}>Fetch Bank of Canada USD/CAD</button>
    <form className="controls" onSubmit={e => { e.preventDefault(); setBusy(true); setNotice(''); void load(source).catch(err => setNotice(message(err))).finally(() => setBusy(false)); }}><fieldset disabled={busy}><label>Stored source<select value={source} onChange={e => { setSource(e.target.value); setState(null); }} required><option value="">Choose source</option>{sources.map(s => <option key={s}>{s}</option>)}</select></label><button disabled={!source}>Inspect latest known rates</button></fieldset></form>
    {state && <><p className="muted">Information cutoff: {dateLabel(state.as_of)}</p><Table headers={['Currency', 'CAD per unit', 'Observation time', 'Known at']} rows={state.rates.map(r => [r.currency, r.rate, dateLabel(r.at), dateLabel(r.available_at)])}/></>}
  </section><section className="panel"><h2>Record a manual rate</h2><p className="muted">Use an identified source. The platform cannot verify manually entered rates; they remain separately labelled. Enter the actual observation time, not an invented historical publication time.</p><form className="controls" onSubmit={record}><fieldset disabled={busy}>
    <label>Source label<input required maxLength={73} value={name} onChange={e => setName(e.target.value)}/></label><label>Foreign currency<input required pattern="[A-Z]{3}" value={currency} onChange={e => setCurrency(e.target.value.toUpperCase())}/></label><label>CAD per unit<input required value={rate} onChange={e => setRate(e.target.value)}/></label><label>Observation time (ISO with offset)<input required value={at} onChange={e => setAt(e.target.value)}/></label><button>Review and record</button>
    </fieldset></form><p role="status">{notice}</p></section></>;
}

export function ConsolidatedView({ books, datasets, sources }: { books: Book[]; datasets: string[]; sources: string[] }) {
  const [ledger, setLedger] = useState<Book['ledger']>('simulated');
  const [selected, setSelected] = useState<string[]>([]);
  const [dataset, setDataset] = useState('');
  const [source, setSource] = useState('');
  const [age, setAge] = useState(72);
  const [fxAge, setFxAge] = useState(96);
  const [result, setResult] = useState<PortfolioSummary | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function inspect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError(''); setResult(null);
    try { setResult(await api<PortfolioSummary>(`portfolio-summary/${ledger}?${new URLSearchParams({ books: selected.join(','), dataset, max_age_hours: String(age), fx_source: source, fx_max_age_hours: String(fxAge) })}`)); }
    catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  return <section className="panel"><h2>Consolidated portfolio report</h2><p className="muted">Explicitly select books from one ledger only; ensure they represent distinct holdings. No records are merged. All required marks and FX rates must be available.</p><form className="controls" onSubmit={inspect}><fieldset disabled={busy}>
    <label>Ledger<select value={ledger} onChange={e => { setLedger(e.target.value === 'manual' ? 'manual' : 'simulated'); setSelected([]); setResult(null); }}><option value="simulated">Simulated</option><option value="manual">Manual</option></select></label>
    <label>Market dataset<select required value={dataset} onChange={e => { setDataset(e.target.value); setResult(null); }}><option value="">Select</option><option value="cash-only">Cash-only report (no holdings)</option>{datasets.map(d => <option key={d}>{d}</option>)}</select></label>
    <label>FX source<select required value={source} onChange={e => { setSource(e.target.value); setResult(null); }}><option value="">Select</option><option value="cad-only">CAD only (no foreign rates)</option>{sources.map(s => <option key={s}>{s}</option>)}</select></label>
    <label>Max price age (h)<input type="number" min={0} max={8760} required value={age} onChange={e => { setAge(Number(e.target.value)); setResult(null); }}/></label><label>Max FX age (h)<input type="number" min={0} max={8760} required value={fxAge} onChange={e => { setFxAge(Number(e.target.value)); setResult(null); }}/></label>
    </fieldset><fieldset disabled={busy} className="checkbox-list">{books.filter(b => b.ledger === ledger).map(b => <label key={b.id}><input type="checkbox" checked={selected.includes(b.id)} onChange={e => { setSelected(old => e.target.checked ? [...old, b.id] : old.filter(id => id !== b.id)); setResult(null); }}/>{b.name}</label>)}</fieldset><button disabled={busy || !selected.length || !dataset || !source}>Inspect selected portfolios</button></form>
    {error && <p role="alert" className="error">{error}</p>}{result && <><p className="muted">As of {dateLabel(result.as_of)} · {result.ledger} · {result.dataset}</p><Table headers={['Book', 'Native net marked values']} rows={result.books.map(b => [b.name, amounts(b.native)])}/><p>Native combined: {amounts(result.native)}</p>{result.fx_error && <p role="alert" className="error">CAD report unavailable: {result.fx_error}. Native values remain valid.</p>}{result.cad_valuation && <CadReport value={result.cad_valuation} labels={result.labels}/>}</>}</section>;
}

function ReviewEvidence({ item, registry, onSaved, onCancel }: {
  item: Information; registry: Registry; onSaved: () => void; onCancel: () => void;
}) {
  const [id] = useState(() => crypto.randomUUID());
  const [priority, setPriority] = useState(item.priority);
  const [listings, setListings] = useState(item.listings);
  const [note, setNote] = useState(item.review_note ?? '');
  const [busy, setBusy] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [error, setError] = useState('');
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !window.confirm('Save a timestamped assessment? Original evidence remains unchanged.')) return;
    setBusy(true); setAttempted(true); setError('');
    try {
      await api(`information/${item.id}/review`, {
        id, previous_id: item.review_id ?? null, priority, listings, note, confirmed: true,
      });
      onSaved();
    } catch (err) { setError(`${message(err)}. Retry the same assessment or refresh the inbox before starting another.`); }
    finally { setBusy(false); }
  }
  return <section className="panel"><h2>Review evidence</h2><h3>{item.title}</h3>
    <p className="muted">Your assessment, not a verified fact or trading signal. Later reviews never rewrite earlier information.</p>
    <form className="controls" onSubmit={save}><fieldset disabled={busy || attempted}>
      <label>Priority<select value={priority} onChange={e => setPriority(e.target.value as Information['priority'])}><option>routine</option><option>material</option><option>urgent</option></select></label>
      <label>Affected listings<select multiple value={listings} onChange={e => setListings(Array.from(e.target.selectedOptions, o => o.value))}>{registry.listings.map(r => <option key={r.listing_id} value={r.listing_id}>{r.symbol} · {r.venue}</option>)}</select></label>
      <label>Assessment / uncertainty<textarea maxLength={5000} value={note} onChange={e => setNote(e.target.value)}/></label>
    </fieldset><div className="actions"><button disabled={busy}>{attempted ? 'Retry same assessment' : 'Confirm assessment'}</button><button type="button" className="secondary" disabled={busy} onClick={() => { if (!attempted || window.confirm('Check whether the assessment was saved before abandoning this draft. Close?')) onCancel(); }}>Close</button></div></form>
    {error && <p role="alert" className="error">{error}</p>}
  </section>;
}

export function InformationView({ registry }: { registry: Registry }) {
  const [reviewItem, setReviewItem] = useState<Information | null>(null);
  const [state, setState] = useState<InformationState | null>(null);
  const [filter, setFilter] = useState('');
  const [priorityFilter, setPriorityFilter] = useState('');
  const [reviewFilter, setReviewFilter] = useState('');
  const [query, setQuery] = useState('');
  const [request, setRequest] = useState({ query: '', filter: '', priority: '', reviewed: '', offset: 0, asOf: '' });
  const pageSize = 50;
  const [source, setSource] = useState('');
  const [title, setTitle] = useState('');
  const [url, setUrl] = useState('');
  const [notes, setNotes] = useState('');
  const [published, setPublished] = useState('');
  const [priority, setPriority] = useState<Information['priority']>('routine');
  const [listings, setListings] = useState<string[]>([]);
  const [id, setId] = useState(() => crypto.randomUUID());
  const [attempted, setAttempted] = useState(false);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [inboxError, setInboxError] = useState('');
  function refreshInbox() { setReviewItem(null); setInboxError(''); setState(null); setRequest(old => ({ ...old, offset: 0, asOf: '' })); }
  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (reviewItem) return; setInboxError(''); setState(null);
    setRequest({ query, filter, priority: priorityFilter, reviewed: reviewFilter, offset: 0, asOf: '' });
  }
  function page(offset: number) {
    if (!state || reviewItem) return;
    setInboxError('');
    setRequest(old => ({ ...old, offset, asOf: state.as_of })); setState(null);
  }
  useEffect(() => {
    let active = true;
    let inFlight = false;
    async function poll() {
      if (inFlight) return;
      inFlight = true;
      const isWatchlist = request.filter.startsWith('watchlist:');
      const params = new URLSearchParams({ q: request.query, relevance: isWatchlist ? 'watchlist' : request.filter || 'all', offset: String(request.offset), limit: String(pageSize) });
      if (request.priority) params.set('priority', request.priority);
      if (request.reviewed) params.set('reviewed', request.reviewed);
      if (request.asOf) params.set('as_of', request.asOf);
      if (isWatchlist) params.set('watchlist', request.filter.slice(10));
      try { const next = await api<InformationState>(`information?${params}`); if (active) { setState(next); setInboxError(''); } }
      catch (err) { if (active) setInboxError(message(err)); }
      finally { inFlight = false; }
    }
    if (!reviewItem) void poll();
    const timer = request.asOf || reviewItem ? undefined : window.setInterval(() => void poll(), 15000);
    return () => { active = false; if (timer !== undefined) window.clearInterval(timer); };
  }, [request, reviewItem]);
  async function fetchPress() {
    if (busy || !window.confirm('Retrieve the official Bank of Canada press release feed?')) return;
    setBusy(true); setNotice('');
    try { const result = await api<{ inserted: number }>('information/bank-of-canada', { confirmed: true }); refreshInbox(); setNotice(`Added ${result.inserted} new headlines.`); }
    catch (err) { setNotice(message(err)); } finally { setBusy(false); }
  }
  async function record(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (busy || saved || reviewItem || !window.confirm('Save this information record and its explicit relevance labels?')) return;
    setBusy(true); setAttempted(true); setNotice('');
    try { await api('information', { id, source, title, url, notes, published_at: published || null, priority, listings, confirmed: true }); setSaved(true); refreshInbox(); setNotice('Information recorded.'); }
    catch (err) { setNotice(`${message(err)}. Retry the same draft or start a new one after checking the inbox.`); } finally { setBusy(false); }
  }
  function reset() { if (attempted && !saved && !window.confirm('Check whether this record already exists before abandoning its retry identity. Continue?')) return;
    setId(crypto.randomUUID()); setAttempted(false); setSaved(false); setTitle(''); setUrl(''); setNotes(''); setPublished(''); setListings([]); setNotice(''); }
  const held = (item: Information) => item.listings.flatMap(id => state?.held[id] ?? []);
  return <><section className="panel"><h2>Information inbox</h2><p className="muted">Evidence for review, not verified investment signals. Headline imports are unlinked and routine until assessed; no inferred ticker matches or automated trades.</p><div className="actions"><button disabled={busy || !!reviewItem} onClick={() => void fetchPress()}>Fetch Bank of Canada press headlines</button><button className="secondary" disabled={busy || !!reviewItem} onClick={refreshInbox}>Refresh inbox</button></div>
    <form className="controls" onSubmit={applyFilters}><label>Search all stored evidence<input maxLength={500} value={query} onChange={e => setQuery(e.target.value)} placeholder="Headline, source or notes"/></label><label>Relevance filter<select value={filter} onChange={e => setFilter(e.target.value)}><option value="">All information</option><option value="unlinked">Unlinked / macro</option><option value="manual">Held in manual portfolios</option><option value="simulated">Held in simulated portfolios</option>{Object.keys(registry.watchlists).map(w => <option key={w} value={`watchlist:${w}`}>{w}</option>)}</select></label><label>Priority<select value={priorityFilter} onChange={e => setPriorityFilter(e.target.value)}><option value="">Any priority</option>{['routine', 'material', 'urgent'].map(p => <option key={p}>{p}</option>)}</select></label><label>Review status<select value={reviewFilter} onChange={e => setReviewFilter(e.target.value)}><option value="">All</option><option value="false">Needs review</option><option value="true">Reviewed</option></select></label><button disabled={!!reviewItem}>Apply filters</button></form>
    {(query !== request.query || filter !== request.filter || priorityFilter !== request.priority || reviewFilter !== request.reviewed) && <p className="muted">Select Apply filters to update results.</p>}
    <p className="muted">Newest received first. Newest view refreshes every 15 seconds; browsing pages uses a fixed information cutoff. Watchlist membership is current. {state && `As of ${dateLabel(state.as_of)}`}</p><div className="information-list">{state?.items.map(item => <article key={item.id}><div className="eyebrow">{item.source} · {item.priority}</div><h3>{item.title}</h3>{item.reported_byline && <p className="muted">Publisher-reported byline: {item.reported_byline} (unverified speaker)</p>}{item.candidate_companies && <p className="muted">Company candidates (not verified): {Object.entries(item.candidate_companies).map(([id, names]) => `${registry.listings.find(r => r.instrument_id === id)?.symbol ?? id}: ${names.join(", ")}`).join(" · ")}</p>}<p className="muted">Published: {dateLabel(item.published_at)} · Known: {dateLabel(item.available_at)}</p><p>{item.listings.map(id => registry.listings.find(r => r.listing_id === id)?.symbol ?? id).join(', ') || 'No explicit instrument links'}</p>{held(item).length > 0 && <p className="muted">Held at cutoff: {[...new Set(held(item).map(book => `${book.name} (${book.ledger})`))].join(', ')}</p>}{item.notes && <p className="notes">{item.notes}</p>}{item.reviewed_at && <p className="muted">Reviewed: {dateLabel(item.reviewed_at)} {item.review_note}</p>}<div className="actions"><button className="secondary" onClick={() => setReviewItem(item)} disabled={busy || !!reviewItem}>{item.review_id ? 'Revise assessment' : 'Review and link'}</button></div>{item.url && <a href={item.url} target="_blank" rel="noreferrer">Open original source ↗</a>}{reviewItem?.id === item.id && <ReviewEvidence key={reviewItem.id + (reviewItem.review_id ?? '')} item={reviewItem} registry={registry} onSaved={() => { setReviewItem(null); refreshInbox(); }} onCancel={() => setReviewItem(null)}/>}</article>)}{state && !state.items.length && <p className="muted">No matching items.</p>}{inboxError && <p role="alert" className="error">{inboxError}</p>}{!state && !inboxError && <p className="muted">Loading evidence…</p>}</div>
    <div className="button-row"><button className="secondary" disabled={!!reviewItem || !state || request.offset === 0} onClick={() => page(Math.max(0, request.offset - pageSize))}>Previous</button><span>{state?.items.length ? `${request.offset + 1}–${request.offset + state.items.length}` : "—"}</span><button className="secondary" disabled={!!reviewItem || !state?.has_more} onClick={() => page(request.offset + pageSize)}>Next</button></div>
  </section><section className="panel"><h2>Capture information</h2><form className="controls" onSubmit={record}><fieldset disabled={busy || attempted || saved}>
    <label>Source<input required maxLength={80} value={source} onChange={e => setSource(e.target.value)}/></label><label>Title<input required maxLength={500} value={title} onChange={e => setTitle(e.target.value)}/></label><label>Source URL (optional)<input type="url" maxLength={2000} value={url} onChange={e => setUrl(e.target.value)}/></label><label>Published (ISO with offset, optional)<input value={published} onChange={e => setPublished(e.target.value)}/></label><label>Priority (your assessment)<select value={priority} onChange={e => setPriority(e.target.value as Information['priority'])}><option>routine</option><option>material</option><option>urgent</option></select></label>
    <label>Explicitly affected listings<select multiple value={listings} onChange={e => setListings(Array.from(e.target.selectedOptions, option => option.value))}>{registry.listings.map(r => <option key={r.listing_id} value={r.listing_id}>{r.symbol} · {r.venue}</option>)}</select></label><label>Notes / uncertainty<textarea maxLength={5000} value={notes} onChange={e => setNotes(e.target.value)}/></label></fieldset><div className="actions"><button disabled={busy || saved || !!reviewItem}>{attempted ? 'Retry same record' : 'Review and save'}</button><button type="button" className="secondary" disabled={busy} onClick={reset}>New draft</button></div></form><p role="status">{notice}</p></section></>;
}

export function PortfolioResearchView() {
  const [files, setFiles] = useState<string[]>([]);
  const [runs, setRuns] = useState<string[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [quantity, setQuantity] = useState('10');
  const [threshold, setThreshold] = useState('102');
  const [initial, setInitial] = useState('25000');
  const [fee, setFee] = useState('1');
  const [slippage, setSlippage] = useState(10);
  const [wait, setWait] = useState(96);
  const [name, setName] = useState('');
  const [result, setResult] = useState<ResearchRun | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function refreshRuns() { setRuns(await api<string[]>('research/runs')); }
  useEffect(() => { void Promise.all([api<string[]>('experiments').then(setFiles), refreshRuns()]).catch(err => setError(message(err))); }, []);
  async function run(synthetic: boolean) {
    if (busy || (!synthetic && !window.confirm('Run and retain this exploratory experiment, including a failed result?'))) return;
    setBusy(true); setError(''); setResult(null);
    try {
      if (synthetic) setResult(await api<ResearchRun>(`simulation/portfolio-demo?${new URLSearchParams({ quantity, threshold, slippage_bps: String(slippage) })}`));
      else { const report = await api<ResearchRun>('research/run', { experiments: selected, initial_cash: initial, quantity, threshold, fee, slippage_bps: slippage, max_wait_hours: wait, confirmed: true }); setResult(report); await refreshRuns(); }
    } catch (err) { setError(message(err)); } finally { setBusy(false); }
  }
  async function load() { setBusy(true); setError(''); setResult(null); try { setResult({ ...await api<ResearchRun>(`research/run?${new URLSearchParams({ name })}`), name }); } catch (err) { setError(message(err)); } finally { setBusy(false); } }
  const strategy = result?.strategy, benchmark = result?.benchmark;
  return <section className="panel"><h2>Portfolio strategy laboratory</h2><p className="muted">Long-only, shared cash, aligned bar intervals, one currency. Target fixed shares when raw close meets the threshold; compare with a fixed-share hold target using identical starting cash and costs. No validated alpha, dividends, settlement, liquidity or financing model.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); void run(false); }}><fieldset disabled={busy}>
      <label>Shares per eligible listing<input required value={quantity} onChange={e => setQuantity(e.target.value)}/></label><label>Close threshold<input required value={threshold} onChange={e => setThreshold(e.target.value)}/></label><label>Slippage (bps)<input type="number" min={0} max={9999} required value={slippage} onChange={e => setSlippage(Number(e.target.value))}/></label>
      <label>Initial cash (frozen runs)<input required value={initial} onChange={e => setInitial(e.target.value)}/></label><label>Fee per fill (frozen runs)<input required value={fee} onChange={e => setFee(e.target.value)}/></label><label>Order expiry hours (frozen runs)<input type="number" min={1} max={8760} value={wait} onChange={e => setWait(Number(e.target.value))}/></label>
      <label>Frozen inputs (one per listing)<select multiple value={selected} onChange={e => setSelected(Array.from(e.target.selectedOptions, option => option.value))}>{files.map(file => <option key={file}>{file}</option>)}</select></label></fieldset><div className="actions"><button disabled={busy || !selected.length}>Run and save frozen experiment</button><button type="button" className="secondary" disabled={busy} onClick={() => void run(true)}>Run synthetic portfolio demo</button></div></form><p className="muted">Synthetic demo uses fixed CAD 25,000, CAD 1 per fill and 96-hour expiry. The frozen run rejects historical bulk downloads whose availability overlaps subsequent bars.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); void load(); }}><fieldset disabled={busy}><label>Saved run<select value={name} onChange={e => setName(e.target.value)}><option value="">Select</option>{runs.map(r => <option key={r}>{r}</option>)}</select></label><button disabled={!name}>Inspect saved result</button></fieldset></form>
    {error && <p role="alert" className="error">{error}</p>}{result && <><p role="status">{result.name ? `Exploratory run · ${result.name} · ${result.status}${result.synthetic ? ' · synthetic inputs' : ''}` : 'Synthetic demonstration only'}</p>{result.error && <p className="error">{result.error}</p>}{result.parameters && <details><summary>Recorded parameters and input provenance</summary><pre>{JSON.stringify({ parameters: result.parameters, inputs: result.inputs }, null, 2)}</pre></details>}</>}
    {strategy && benchmark && <><div className="metrics"><Metric label="Strategy return (raw marked)" value={percent(strategy.total_return)}/><Metric label="Hold-target return" value={percent(benchmark.total_return)}/><Metric label="Strategy max drawdown" value={percent(strategy.max_drawdown)}/><Metric label="Hold-target max drawdown" value={percent(benchmark.max_drawdown)}/></div>
      <h3>Strategy equity ({strategy.currency})</h3><LinePlot values={strategy.points.map(p => Number(p.equity))} dates={strategy.points.map(p => p.at)} label="Exploratory strategy equity"/><h3>Hold-target benchmark equity</h3><LinePlot values={benchmark.points.map(p => Number(p.equity))} dates={benchmark.points.map(p => p.at)} label="Exploratory hold-target equity"/>
      <Table headers={['Known at', 'Strategy equity', 'Benchmark equity', 'Strategy cash', 'Drawdown']} rows={strategy.points.slice(-100).map((p, i, rows) => [dateLabel(p.at), p.equity, benchmark.points[strategy.points.length - rows.length + i]?.equity, p.cash, percent(p.drawdown)])}/><h3>Strategy attempts (latest 100)</h3><Table headers={['Decision', 'Attempt', 'Status', 'Simulated fills']} rows={strategy.attempts.slice(-100).map(a => [dateLabel(a.decision_at), dateLabel(a.at), a.status, a.fills.map(f => `${f.symbol}: ${f.quantity} @ ${f.price}, fee ${f.fee}`).join(' · ') || '—'])}/><p className="muted">Pending target at end: {strategy.pending ? 'Yes, unexecuted' : 'No'}. Benchmark is a matched fixed-share target, not a market index or a fully invested benchmark.</p></>}
  </section>;
}

type StatementPreview = { fingerprint: string; rows: Record<string, string>[]; duplicates: number; new_entries: number };
const statementHeader = 'transaction_id,effective_at,kind,currency,amount,listing_id,quantity,price,fee,fee_currency';

export function StatementView({ book, onRecorded }: { book: Book; onRecorded: () => Promise<void> }) {
  const [source, setSource] = useState('');
  const [content, setContent] = useState('');
  const [preview, setPreview] = useState<StatementPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [page, setPage] = useState(0);
  const path = `portfolio/${book.ledger}/${book.id}`;
  function updateContent(value: string) { setContent(value); setPreview(null); setPage(0); setNotice(''); }
  async function inspect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setNotice(''); setPreview(null); setPage(0);
    try { setPreview(await api<StatementPreview>(`${path}/statement-preview`, { source, content })); }
    catch (err) { setNotice(message(err)); } finally { setBusy(false); }
  }
  async function apply() {
    if (busy || !preview || !window.confirm(`Import ${preview.new_entries} new entries into ${book.ledger} / ${book.name}? Review existing manually recorded transactions first. This records completed transactions, not orders.`)) return;
    setBusy(true); setNotice('');
    try { const result = await api<{ inserted: number }>(`${path}/statement-import`, { source, content, fingerprint: preview.fingerprint, confirmed: true });
      setPreview(null); setNotice(`Imported ${result.inserted} new transactions. Exact statement retries retain original availability.`); await onRecorded(); }
    catch (err) { setNotice(`${message(err)}. Check transaction history; retrying the same input is safe.`); } finally { setBusy(false); }
  }
  return <section className="panel"><h2>Statement import · {book.name} ({book.ledger})</h2><p className="muted">Broker-neutral normalized CSV only; not a native brokerage-format importer. Use a stable source label for this account and stable transaction IDs from the statement. Imported transactions cannot automatically be matched to manually recorded entries or other books. No broker connection; data stays local.</p>
    <details><summary>Required CSV format</summary><p>Use the exact header below. For cash, fill only currency and signed amount. For fills, use a registered listing UUID, its quoted currency, signed quantity, positive price and optional nonnegative fee and fee currency. Times require a timezone. Leave irrelevant cells blank.</p><pre>{statementHeader}{'\nexample-cash,2026-01-02T12:00:00Z,cash,CAD,1000,,,,,'}</pre></details>
    <form className="controls" onSubmit={inspect}><fieldset disabled={busy}><label>Stable statement source / account label<input required maxLength={100} value={source} onChange={e => { setSource(e.target.value); setPreview(null); }}/></label>
    <label>Load normalized CSV<input type="file" accept=".csv,text/csv" onChange={e => { const file = e.target.files?.[0]; if (file) { if (file.size > 800000) { updateContent(''); setNotice('File too large; split into smaller statements.'); return; } setBusy(true); updateContent(''); void file.text().then(updateContent).catch(err => setNotice(message(err))).finally(() => setBusy(false)); } }}/></label>
    <label className="full-width">CSV content<textarea required maxLength={200000} rows={6} value={content} onChange={e => updateContent(e.target.value)}/></label><button>Preview without writing</button></fieldset></form>
    {preview && <><div className="metrics"><Metric label="New transactions" value={preview.new_entries}/><Metric label="Exact imported retries" value={preview.duplicates}/></div><Table headers={['External ID', 'Effective', 'Kind', 'Listing', 'Currency', 'Amount / quantity', 'Price', 'Fee']} rows={preview.rows.slice(page * 50, (page + 1) * 50).map(r => [r.source_id, dateLabel(r.effective_at ?? null), r.kind, r.symbol ?? 'Cash', r.currency, r.amount ?? r.quantity, r.price ?? '—', r.fee ? `${r.fee} ${r.fee_currency}` : '—'])}/><div className="actions"><button className="secondary" disabled={busy || page === 0} onClick={() => setPage(p => p - 1)}>Previous</button><span>Rows {page * 50 + 1}–{Math.min((page + 1) * 50, preview.rows.length)} of {preview.rows.length}</span><button className="secondary" disabled={busy || (page + 1) * 50 >= preview.rows.length} onClick={() => setPage(p => p + 1)}>Next</button></div><p className="muted">Archive evidence and record all entries atomically. Preview does not certify reconciliation or identify duplicate manual entries.</p><button disabled={busy} onClick={() => void apply()}>Confirm statement import</button></>}
    <p role="status">{notice}</p></section>;
}
