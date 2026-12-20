// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import type { Registry } from './api';
import { dateLabel, message, Metric, Table } from './components';

type Source = { id: string; provider: string; title: string; kind: 'feed' | 'sec' | 'wdi' | 'valet'; url: string; reference: string; access: string; priority: string; status: string; attempt: string | null; archive_allowed: boolean; route: string | null; local_model: boolean; capture_allowed: boolean; review_required: boolean; objective_supported: boolean; objective_route_status: 'unsupported' | 'not_required' | 'route_present' | 'route_missing' | 'identity_changed'; objective_configured: boolean; objective_listing: string | null; exact_issuer_ticker: boolean; objective_enabled: boolean; objective_status: string; objective_attempt: string | null };
type Catalog = { total: number; matched: number; offset: number; scheduled: string[]; objective_scheduled: number; objective_runtime: { backend_sec_contact_configured: boolean; worker_heartbeat: string | null; worker_status: string | null }; status_counts: Record<string, number>; sources: Source[]; directories: { id: string; name: string; reference: string; count: number; status: string }[] };
type Indicator = { source: string; retrieved_at: string; archived: boolean; inserted: number; observations: { country: string; year: string; value: number | string | null }[] };
type PolicyHistory = { source: string; url: string; as_of: string; history: boolean; observations: { period: string; available_at: string; value: string | null }[] };
type Preview = { retrieved_at: string; items: { title: string; url: string; provider_seen: string; author?: string }[] };
type Attempts = { source: string; attempts: { started_at: string; finished_at: string | null; status: string; received: number | null; inserted: number | null; rejected: number | null }[] };
const PAGE = 50;

export function SourceCatalog({ registry }: { registry: Registry }) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [provider, setProvider] = useState('');
  const [q, setQ] = useState('');
  const [status, setStatus] = useState('');
  const [applied, setApplied] = useState({ provider: '', q: '', status: '' });
  const offset = catalog?.offset ?? 0;
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [attempts, setAttempts] = useState<Attempts | null>(null);
  const [indicator, setIndicator] = useState<Indicator | null>(null);
  const [policy, setPolicy] = useState<PolicyHistory | null>(null);
  const [policyCutoff, setPolicyCutoff] = useState('');
  const [policyVersions, setPolicyVersions] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [publicProvider, setPublicProvider] = useState('gdelt');
  const [topic, setTopic] = useState('inflation');
  const [actor, setActor] = useState('');
  const [setupListing, setSetupListing] = useState('');
  const routeForm = useRef<HTMLFormElement>(null);
  const equities = registry.listings.filter(x => x.asset_class === 'equity');
  const [routing, setRouting] = useState<Source | null>(null);
  const [routeListing, setRouteListing] = useState('');
  const [modelAllowed, setModelAllowed] = useState(false);
  const [feedProvider, setFeedProvider] = useState('fed');
  const [feedTitle, setFeedTitle] = useState('');
  const [feedUrl, setFeedUrl] = useState('');
  const loadNumber = useRef(0);
  async function load(next = offset, filter = applied.provider, text = applied.q, state = applied.status) {
    const request = ++loadNumber.current;
    const params = new URLSearchParams({ provider: filter, q: text, state, offset: String(next), limit: String(PAGE) });
    const result = await api<Catalog>(`sources?${params}`);
    if (request === loadNumber.current) { setCatalog(result); setApplied({ provider: filter, q: text, status: state }); }
  }
  useEffect(() => { void load(0, '', '', '').catch(err => setNotice(message(err))); }, []);
  useEffect(() => { if (routing) routeForm.current?.scrollIntoView({ block: 'nearest' }); }, [routing]);
  async function action(fn: () => Promise<string>, refresh = true) {
    if (busy) return;
    setBusy(true); setNotice('');
    try { const text = await fn(); if (refresh) await load(applied.status ? 0 : offset); setNotice(text); }
    catch (err) { setNotice(message(err)); }
    finally { setBusy(false); }
  }
  function quickSearch(filter: string, text: string, state = '') {
    setProvider(filter); setQ(text); setStatus(state); setRouting(null); setAttempts(null);
    void action(async () => { await load(0, filter, text, state); return 'Search updated.'; }, false);
  }
  function acquire(source: Source, archive = false) {
    if (!window.confirm(archive ? `Archive ${source.title} with actual receipt timestamps? Confirm the Bank of Canada terms permit your use.` : `Request ${source.title} from ${source.provider}? Review source terms before use.`)) return;
    setAttempts(null);
    void action(async () => {
      if ((source.kind === 'wdi' || source.kind === 'valet')) {
        const response = await api<Indicator>(`sources/${source.id}/preview`, { confirmed: true, archive });
        setIndicator(response);
        if (archive) { setPolicy(null); return `${response.inserted} captured observations archived; retrieval times only.`; }
        return 'Numeric preview loaded; no historical availability claim or saved observations.';
      }
      const result = await api<{ inserted: number; rejected: number }>(`sources/${source.id}/refresh`, { confirmed: true });
      return `${result.inserted} new evidence items in Intelligence; ${result.rejected} rejected.`;
    });
  }
  function permission(source: Source) {
    const note = source.capture_allowed
      ? (window.confirm("Revoke future capture and model processing? Existing records are retained; review any deletion obligations separately.") ? "" : null)
      : window.prompt("Record the licence or terms reference explicitly permitting automated retrieval and persistent headline/link metadata for this research use. Public RSS access alone is not permission. Do not enter secrets.");
    if (note === null || (!source.capture_allowed && !note.trim())) return;
    void action(async () => { await api(`sources/${source.id}/capture-permission`, { note: note.trim(), confirmed: true }); return note.trim() ? "Capture permission recorded; model permission is separate." : "Future capture blocked."; });
  }
  function schedule(source: Source) {
    const previous = catalog?.scheduled ?? [];
    const ids = previous.includes(source.id) ? previous.filter(id => id !== source.id) : [...previous, source.id];
    if (!window.confirm(`Enable ${ids.length} scheduled headline/filing sources? Existing schedule is replaced.`)) return;
    void action(async () => { await api('sources/schedule', { ids, confirmed: true }); return 'Schedule updated.'; });
  }
  function objectiveSchedule(source: Source) {
    const enable = !source.objective_enabled;
    const confirmation = enable
      ? `Enable free objective facts for ${source.title}? Verify the issuer route (if applicable) and data terms. The confirmed mapping cannot be silently changed.`
      : `Pause objective facts for ${source.title}? Existing observations are retained.`;
    if (!window.confirm(confirmation)) return;
    void action(async () => { await api(`sources/${source.id}/objectives`, { enabled: enable, confirmed: true }); return enable ? 'Objective schedule enabled; worker will retrieve when due.' : 'Objective schedule paused.'; });
  }
  function fetchFacts(source: Source) {
    if (!window.confirm(`Retrieve and archive due objective facts for ${source.title}? Existing source terms and cooldowns apply.`)) return;
    setAttempts(null);
    void action(async () => {
      try {
        const result = await api<{ inserted: number }>(`sources/${source.id}/objective-refresh`, { confirmed: true });
        return `${result.inserted} new objective records. Open Fact history for returned counts; unchanged facts are not duplicated.`;
      } catch (err) {
        await load().catch(() => undefined);
        throw err;
      }
    });
  }
  return <><section className="panel"><h2>Source catalog</h2><p>Current public endpoint inventory, not an investable universe. Directory discovery reads metadata only; live acquisition and reuse rights require verification. Free objective schedules: route a SEC issuer to a verified equity, then Schedule facts; the policy rate needs no company route. No paid services are enabled.</p>
    <div className="metrics"><Metric label="Known endpoints" value={catalog?.total ?? '—'}/><Metric label="Last retrieval succeeded" value={catalog?.status_counts.success ?? '—'}/><Metric label="Last retrieval failed" value={catalog?.status_counts.failed ?? '—'}/><Metric label="Matching" value={catalog?.matched ?? '—'}/><Metric label="Scheduled (maximum 12)" value={catalog?.scheduled.length ?? 0}/><Metric label="Objective schedules (maximum 12)" value={catalog?.objective_scheduled ?? 0}/></div>
    {catalog && <><p>Last worker heartbeat: {dateLabel(catalog.objective_runtime.worker_heartbeat)} · {catalog.objective_runtime.worker_status ?? 'No objective worker check recorded'}. A heartbeat is not proof of current activity.</p><p>SEC contact in backend: {catalog.objective_runtime.backend_sec_contact_configured ? 'configured' : 'missing or invalid'}. The worker has its own environment; restart both after changing <code>SEC_USER_AGENT</code>.</p>{catalog.objective_scheduled === 0 && <p className="notice">No objective schedules. Select SEC EDGAR, search a registered company, verify the CIK, save Route (model optional), then Schedule facts. If absent, discover the SEC directory. For V39079, review Bank of Canada terms and Schedule facts without a route.</p>}<p className="muted">Fetch facts now is available only for enabled schedules and uses the same three-day issuer / daily rate and shared host cooldowns as the worker. Refresh the search to update worker status.</p></>}
    {notice && <p role="status" className="notice">{notice}</p>}
    <section className="panel"><h3>First-time objective data setup</h3>
      <p>Start with one registered equity. Search its ticker, then verify the issuer and CIK against the official SEC directory. Search results are candidates only; no route or schedule is set by searching.</p>
      <div className="controls"><fieldset disabled={busy || !catalog}>
        <label>Registered equity<select value={setupListing} onChange={e => setSetupListing(e.target.value)}><option value="">Choose an equity</option>{equities.map(x => <option key={x.listing_id} value={x.listing_id}>{x.symbol} · {x.venue}</option>)}</select></label>
        <button disabled={!equities.some(x => x.listing_id === setupListing)} onClick={() => { const item = equities.find(x => x.listing_id === setupListing); if (item) quickSearch('sec', item.symbol); }}>Find SEC issuer</button>
        <button className="secondary" onClick={() => quickSearch('valet', 'V39079')}>Find policy rate</button>
        <button className="secondary" onClick={() => quickSearch('', '', 'facts')}>Show enabled facts</button>
      </fieldset></div>
      {!equities.length && <p className="muted">No registered equities loaded. Use Registry to register a listing before configuring company facts.</p>}
      <p>For a verified issuer: <strong>Route → Save route → Schedule facts → Fetch facts now</strong> (if due). For the policy rate, review <a href="https://www.bankofcanada.ca/terms/" target="_blank" rel="noreferrer">Bank of Canada terms</a> and skip Route. Local interpretation is optional and off by default for new routes.</p>
    </section>
    <details><summary>Discover more from official directories</summary><p>SEC requires <code>SEC_USER_AGENT</code> with a contact email in the backend environment. A request does not enable bulk polling.</p>
      <Table headers={['Directory', 'Known', 'Status', 'Action']} rows={(catalog?.directories ?? []).map(d => [<a href={d.reference} target="_blank" rel="noreferrer">{d.name}</a>, d.count, d.status, <button className="secondary" disabled={busy} onClick={() => { if (window.confirm(`Retrieve directory metadata from ${d.name}? No schedules will be enabled.`)) void action(async () => { const r = await api<{ discovered: number }>(`sources/discover/${d.id}`, { confirmed: true }); return `${r.discovered} unique endpoints discovered from ${d.name}.`; }); }}>Discover</button>])}/></details>
    <details><summary>Add a reviewed public feed</summary><p>Only paths supported by existing publisher adapters. Verify the source terms. Adding a feed does not enable polling.</p><form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Add this reviewed public feed?')) return; void action(async () => { await api('sources/add-feed', { provider: feedProvider, title: feedTitle, url: feedUrl, confirmed: true }); setFeedTitle(''); setFeedUrl(''); return 'Feed added.'; }); }}><fieldset disabled={busy}><label>Provider<select value={feedProvider} onChange={e => setFeedProvider(e.target.value)}>{['fed','boc','statcan','canada','bls','ecb','eia','ftc','fda','doj','sec_news','ars','aws','guardian'].map(k => <option key={k}>{k}</option>)}</select></label><label>Title<input required maxLength={200} value={feedTitle} onChange={e => setFeedTitle(e.target.value)}/></label><label>Approved HTTPS URL<input required type="url" value={feedUrl} onChange={e => setFeedUrl(e.target.value)}/></label><button>Add feed</button></fieldset></form></details>
    <form className="controls" onSubmit={e => { e.preventDefault(); void action(async () => { await load(0, provider, q, status); return 'Search updated.'; }, false); }}><fieldset disabled={busy}>
      <label>Publisher<select value={provider} onChange={e => setProvider(e.target.value)}><option value="">All</option>{(catalog?.directories ?? []).map(d => <option key={d.id} value={d.id}>{d.name}</option>)}</select></label>
      <label>Search title, ticker or endpoint<input value={q} onChange={e => setQ(e.target.value)} placeholder="e.g. inflation, AAPL"/></label><label>Local acquisition status<select value={status} onChange={e => setStatus(e.target.value)}><option value="">All</option><option value="untried">Not attempted</option><option value="success">Last retrieval succeeded</option><option value="failed">Last retrieval failed</option><option value="pending">Pending / blocked / unknown</option><option value="scheduled">Headline / filing scheduled</option><option value="facts">Objective facts scheduled</option></select></label><button>Search</button>
    </fieldset></form>
    {(provider !== applied.provider || q !== applied.q || status !== applied.status) && <p className="muted">Filters changed. Select Search to apply them; the table still shows the previous search.</p>}
    {routing && <form ref={routeForm} className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Confirm the selected company association and source terms? Local model processing is permitted only if the checkbox is selected.')) return; void action(async () => { await api(`sources/${routing.id}/route`, { listing_id: routeListing || null, local_model: modelAllowed, confirmed: true }); setRouting(null); return 'Route saved. Existing evidence unchanged.'; }); }}><h3>Route · {routing.title}</h3><p>Verify the <a href={routing.url} target="_blank" rel="noreferrer">issuer endpoint</a> against the intended listing before saving. {routing.objective_listing && `Existing objective mapping: ${registry.listings.find(x => x.listing_id === routing.objective_listing)?.symbol ?? routing.objective_listing}. Changing it blocks objective acquisition.`}</p><fieldset disabled={busy}><label>Verified company listing<select value={routeListing} onChange={e => { setRouteListing(e.target.value); setModelAllowed(false); }}><option value="">No fixed company / broad drafts</option>{registry.listings.filter(x => x.asset_class === 'equity').map(x => <option key={x.listing_id} value={x.listing_id}>{x.symbol} · {x.venue}</option>)}</select></label><label><input type="checkbox" checked={modelAllowed} onChange={e => setModelAllowed(e.target.checked)}/> Source terms permit local model interpretation and storing derived drafts</label><button>Save route</button><button type="button" className="secondary" onClick={() => setRouting(null)}>Cancel</button></fieldset></form>}
    <Table headers={['Source', 'Access / priority', 'Last attempt', 'Actions']} rows={(catalog?.sources ?? []).map(s => [<><a href={s.url} target="_blank" rel="noreferrer">{s.title}</a><small className="source-meta">{s.provider}{s.exact_issuer_ticker && " · exact ticker candidate"}{s.kind === "sec" && ` · ${s.url.match(/CIK\d{10}/)?.[0] ?? "verify issuer"}`} · <a href={s.reference} target="_blank" rel="noreferrer">directory</a></small></>, <>{s.access}<small className="source-meta">{s.priority}{s.route && ` · routed: ${registry.listings.find(x => x.listing_id === s.route)?.symbol ?? s.route}${s.local_model ? " · model permitted" : ""}`}{!s.route && s.local_model && ' · unlinked model drafts'}</small></>, <>{s.status}<small className="source-meta">{dateLabel(s.attempt)}</small>{s.objective_supported && <small className="source-meta">Objective facts: {s.objective_enabled ? 'scheduled' : s.objective_configured ? 'paused' : 'not enabled'} · {s.objective_status} · {dateLabel(s.objective_attempt)}{s.objective_route_status === "identity_changed" && <strong> · Mapping changed; restore the confirmed route before acquisition.</strong>}{s.objective_route_status === "route_missing" && " · Verify and save an equity route first."}</small>}</>, <div className="button-row"><button disabled={busy || !s.capture_allowed} onClick={() => acquire(s)}>{(s.kind === 'wdi' || s.kind === 'valet') ? 'Preview' : 'Fetch'}</button>{s.archive_allowed && <button className="secondary" disabled={busy} onClick={() => acquire(s, true)}>Archive rate</button>}<button className="secondary" disabled={busy} onClick={() => { setAttempts(null); void action(async () => { setAttempts(await api<Attempts>(`sources/${s.id}/attempts`)); return 'Recent attempts loaded.'; }, false); }}>History</button>{(s.kind === 'feed' || s.kind === 'sec') && <button className="secondary" disabled={busy || (!s.capture_allowed && !catalog?.scheduled.includes(s.id))} onClick={() => schedule(s)}>{catalog?.scheduled.includes(s.id) ? 'Pause' : 'Schedule'}</button>}{(s.kind === 'feed' || s.kind === 'sec') && <button className="secondary" disabled={busy || !s.capture_allowed} onClick={() => { setRouting(s); setRouteListing(s.route ?? ''); setModelAllowed(s.local_model); }}>Route</button>}{s.objective_supported && <><button className="secondary" disabled={busy || (!s.objective_enabled && s.kind === 'sec' && s.objective_route_status !== 'route_present')} onClick={() => objectiveSchedule(s)}>{s.objective_enabled ? 'Pause facts' : 'Schedule facts'}</button>{s.objective_enabled && <button className="secondary" disabled={busy || (s.kind === 'sec' && (!catalog?.objective_runtime.backend_sec_contact_configured || s.objective_route_status !== 'route_present'))} onClick={() => fetchFacts(s)}>Fetch facts now</button>}<button className="secondary" disabled={busy} onClick={() => { setAttempts(null); void action(async () => { setAttempts(await api<Attempts>(`sources/${s.id}/objective-attempts`)); return 'Objective retrieval history loaded.'; }, false); }}>Fact history</button></>}{s.review_required && <button className="secondary" disabled={busy} onClick={() => permission(s)}>{s.capture_allowed ? "Revoke capture" : "Review rights"}</button>}</div>])}/>
    <div className="button-row"><button className="secondary" disabled={busy || offset === 0} onClick={() => void action(async () => { await load(Math.max(0, offset - PAGE)); return ''; }, false)}>Previous</button><span>{catalog?.matched ? `${offset + 1}–${Math.min(offset + PAGE, catalog.matched)} of ${catalog.matched}` : '0 matches'}</span><button className="secondary" disabled={busy || offset + PAGE >= (catalog?.matched ?? 0)} onClick={() => void action(async () => { await load(offset + PAGE); return ''; }, false)}>Next</button><button className="secondary" disabled={busy || !catalog?.scheduled.length} onClick={() => { if (window.confirm('Pause all catalog source schedules?')) void action(async () => { await api('sources/schedule', { ids: [], confirmed: true }); return 'All catalog schedules paused.'; }); }}>Pause all</button></div>

    {attempts && <><h3>Retrieval history · {attempts.source}</h3><p className="muted">Latest 50 local attempts since history tracking was introduced. Pending may indicate interruption; successful transport does not establish useful or timely information. Counts only; the separate policy-rate archive is opt-in.</p><Table headers={['Started', 'Finished', 'Status', 'Valid returned', 'Stored rows', 'Rejected']} rows={attempts.attempts.map(a => [dateLabel(a.started_at), dateLabel(a.finished_at), a.status, a.received ?? '—', a.inserted ?? '—', a.rejected ?? '—'])}/></>}
    {indicator && <><h3>{indicator.source}</h3><p>Revised data, retrieved {dateLabel(indicator.retrieved_at)}; {indicator.archived ? 'archived with local receipt time' : 'transient preview'}. Not a historical release-time reconstruction.</p><Table headers={['Series area', 'Period', 'Publisher value']} rows={indicator.observations.map(o => [o.country, o.year, o.value ?? '—'])}/></>}
  </section><section className="panel"><h2>Policy-rate observation archive</h2><p>Bank of Canada target overnight rate (%), series V39079 only. Search the catalog for V39079 or daily policy interest rate and select Archive rate. <a href="https://www.bankofcanada.ca/terms/" target="_blank" rel="noreferrer">Source terms</a>. Captures begin on actual receipt, not the historical period date.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); void action(async () => { const params = new URLSearchParams({history: String(policyVersions)}); if (policyCutoff) params.set('as_of', new Date(policyCutoff).toISOString()); setPolicy(await api<PolicyHistory>(`economic/policy-rate?${params}`)); return 'Archive loaded.'; }, false); }}><fieldset disabled={busy}>
      <label>Knowledge cutoff (optional)<input type="datetime-local" value={policyCutoff} onChange={e => { setPolicyCutoff(e.target.value); setPolicy(null); }}/></label><label>Show all captures<input type="checkbox" checked={policyVersions} onChange={e => { setPolicyVersions(e.target.checked); setPolicy(null); }}/></label><button>Inspect archive</button></fieldset></form>
    {policy && <><p><a href={policy.url} target="_blank" rel="noreferrer">{policy.source}</a> · as of {dateLabel(policy.as_of)} · up to 500 {policy.history ? 'captures' : 'latest known periods'}</p><Table headers={['Observation date', 'Known at', 'Rate (%)']} rows={policy.observations.map(o => [o.period, dateLabel(o.available_at), o.value ?? 'Missing'])}/></>}
  </section><section className="panel"><h2>Public news and social preview</h2><p>Fixed public topics only. No positions, research notes or private financial information are transmitted. No full content or previews are stored. Social search may require access not available on the public endpoint.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Request public topic metadata from the selected provider?')) return; void action(async () => { setPreview(await api<Preview>('public-preview', { provider: publicProvider, topic, actor: publicProvider === "bluesky_author" ? actor.trim() : "", confirmed: true })); return 'Transient public preview retrieved.'; }, false); }}><fieldset disabled={busy}>
      <label>Provider<select value={publicProvider} onChange={e => { setPublicProvider(e.target.value); setPreview(null); }}><option value="gdelt">GDELT news</option><option value="bluesky">Bluesky public search</option><option value="bluesky_author">Bluesky public author feed</option><option value="hackernews">Hacker News front page</option></select></label>
      {(publicProvider === "gdelt" || publicProvider === "bluesky") && <label>Topic<select value={topic} onChange={e => { setTopic(e.target.value); setPreview(null); }}>{['inflation', 'rates', 'trade', 'energy', 'technology', 'growth', 'labour', 'credit', 'consumer', 'competition', 'customer', 'supply', 'cloud', 'health', 'regulation', 'earnings'].map(t => <option key={t}>{t}</option>)}</select></label>}{publicProvider === "bluesky_author" && <label>Public author DID<input required maxLength={32} placeholder="did:plc:…" value={actor} onChange={e => { setActor(e.target.value); setPreview(null); }}/></label>}<button>Preview</button>
    </fieldset></form>{preview && <><p className="muted">Retrieved {dateLabel(preview.retrieved_at)}. Provider timestamps are not verified release times.</p><Table headers={['Public link', 'Public author label / ID', 'Provider seen']} rows={preview.items.map(r => [<a href={r.url} target="_blank" rel="noreferrer">{r.title}</a>, r.author || "—", r.provider_seen])}/></>}</section></>;
}
