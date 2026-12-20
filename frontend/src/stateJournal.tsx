// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Registry } from './api';
import { dateLabel, message, Table } from './components';

type Scope = 'global' | 'industry' | 'company';
type StateRow = { id: string; scope: Scope; entity: string; factor: string; metric: string; unit: string;
  period_start: string; period_end: string; value: number; source: string; kind: string; known: string;
  freeze: string; status: string; evidence: string; quote: string;
  evaluation: { label?: { value: number; spread: number; contributors: string[]; evidence_ids: string[] }; error?: { absolute_error: number; signed_error: number } } | null };
type Journal = { records: StateRow[]; as_of: string; has_more: boolean; delay_days: number; financial_delay_days: number;
  rubric: Record<Scope, Record<string, string>> };
type Group = { scope: Scope; factor: string; metric: string; unit: string; timing: string; horizon: string;
  label_kind: string; delay_days: number; samples: number; mae: number; bias: number; rubric: string };
type Estimate = {median: number; spread: number; contributors: string[]; evidence_ids: string[]; claims: number};
type Measurement = {status: string; observation: {value: number; known_at: string; evidence_id: string; source: string} | null};
type Snapshot = {known: string; method: string; status: string; estimate: Estimate | null};
type Comparison = {status: string; method: string; equal_mean: number; weighted_mean?: number;
  equal_mean_absolute_error?: number; weighted_mean_absolute_error?: number;
  weights?: {source: string; samples: number; mae: number | null; weight: number}[]};
type Accuracy = {status: string; protocol: string; deadline: string; captured?: string; freeze?: string;
  prediction?: number; label?: number; absolute_error?: number; signed_error?: number; contributors?: number; comparison?: Comparison};
type StateInventory = {journal_status: string; claim_records: number; claim_targets: number;
  objective_records: number; objective_targets: number; exact_overlap_targets: number;
  snapshot_records: number; snapshot_targets: number; claim_targets_without_snapshot: number};
type AccuracyPage = {inventory: StateInventory; as_of: string; protocol: string; records: (Accuracy & {target: Pick<StateRow, 'scope' | 'entity' | 'factor' | 'metric' | 'unit' | 'period_start' | 'period_end'>})[]; has_more: boolean};
const endpoint = 'company-factors/state-journal';
export type ReviewSeed = { evidence: string; quote: string; scope: Scope; factor: string;
  context: string; period?: {start: string; end: string; basis: string} | null;
  number?: {value: number; unit: string; basis: string} | null };

export function StateJournal({ registry, offered }: { registry: Registry; offered: ReviewSeed | null }) {
  const outer = useRef<HTMLDetailsElement>(null);
  const editor = useRef<HTMLDetailsElement>(null);
  const [review, setReview] = useState<ReviewSeed | null>(null);
  const [formVersion, setFormVersion] = useState(0);
  useEffect(() => { if (offered && outer.current) { outer.current.open = true; outer.current.scrollIntoView({block: 'start'}); } }, [offered]);
  const [state, setState] = useState<Journal | null>(null);
  const [scope, setScope] = useState<Scope>('global');
  const [factor, setFactor] = useState('');
  const [offset, setOffset] = useState(0);
  const [kind, setKind] = useState<'claim' | 'objective' | ''>('');
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState('');
  const [id, setId] = useState(() => crypto.randomUUID());
  const [draft, setDraft] = useState<Record<string, unknown> | null>(null);
  const [estimate, setEstimate] = useState<{target: string; estimate: Estimate | null; measurement: Measurement; snapshots: Snapshot[]; accuracy: Accuracy} | null>(null);
  const [accuracyPage, setAccuracyPage] = useState<AccuracyPage | null>(null);
  const [accuracyOffset, setAccuracyOffset] = useState(0);
  const [reputation, setReputation] = useState<{source: string; groups: Group[]; has_more: boolean} | null>(null);
  const equities = [...new Map(registry.listings.filter(r => r.asset_class === 'equity').map(r => [r.instrument_id, r])).values()];
  async function load(next = 0, cutoff?: string, filter = kind) {
    const query = new URLSearchParams({offset: String(next), kind: filter});
    if (cutoff) query.set('as_of', cutoff);
    const result = await api<Journal>(`${endpoint}?${query}`);
    setState(result); setOffset(next); setKind(filter); setReputation(null); setEstimate(null); setAccuracyPage(null); setAccuracyOffset(0);
  }
  useEffect(() => { void load().catch(e => setNotice(message(e))).finally(() => setBusy(false)); }, []);
  async function refresh(next = 0, cutoff?: string, filter = kind) {
    setBusy(true); setNotice('');
    try { await load(next, cutoff, filter); } catch (e) { setNotice(message(e)); }
    finally { setBusy(false); }
  }
  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (busy) return;
    const form = e.currentTarget;
    let payload = draft;
    if (!payload) {
      const data = Object.fromEntries(new FormData(form));
      const value = Number(data.value);
      if (data.value === '' || !Number.isFinite(value)) return;
      const authored = String(data.authored_at ?? '').trim() || null;
      payload = {...data, id, value, authored_at: authored, confirmed: true};
      if (!window.confirm('Confirm source identity, independence group, evidence, units and target period? This is a normalized research claim, not a verified investment recommendation.')) return;
      setDraft(payload);
    }
    setBusy(true); setNotice('');
    try {
      await api(endpoint, payload);
      setId(crypto.randomUUID()); setDraft(null); form.reset(); setReview(null); setFormVersion(v => v + 1); setFactor('');
      setNotice('State record saved. Mature claims are evaluated automatically by the worker.');
      await load();
    } catch (err) { setNotice(`${message(err)}. Retry the same record or start a new draft.`); }
    finally { setBusy(false); }
  }
  async function inspectEstimate(row: StateRow) {
    if (!state) return;
    setBusy(true); setNotice(''); setEstimate(null);
    try {
      const query = new URLSearchParams({as_of: state.as_of});
      const result = await api<{estimate: Estimate | null; measurement: Measurement; snapshots: Snapshot[]; accuracy: Accuracy}>(`${endpoint}/${row.id}/aggregate?${query}`);
      setEstimate({target: `${row.entity} / ${row.metric} / ${row.period_start} – ${row.period_end} (${row.unit})`, ...result});
    } catch (e) { setNotice(message(e)); }
    finally { setBusy(false); }
  }
  async function inspectAccuracy(next = 0) {
    if (!state) return;
    setBusy(true); setNotice('');
    try {
      const q = new URLSearchParams({as_of: state.as_of, offset: String(next)});
      const result = await api<AccuracyPage>(`company-factors/state-accuracy?${q}`);
      setAccuracyPage(result); setAccuracyOffset(next);
    } catch (err) { setNotice(message(err)); }
    finally { setBusy(false); }
  }
  async function inspect(source: string) {
    setBusy(true); setNotice(''); setReputation(null);
    try {
      const q = new URLSearchParams({source});
      if (state) q.set('as_of', state.as_of);
      const result = await api<{groups: Group[]; has_more: boolean}>(`company-factors/state-reputation?${q}`);
      setReputation({source, ...result});
    } catch (err) { setNotice(message(err)); }
    finally { setBusy(false); }
  }
  return <section className="panel"><details ref={outer}><summary>State journal and source accuracy</summary>
    <p className="muted">Record reviewed, evidence-linked state estimates or independent measurements. A fixed {state?.delay_days ?? 30}-day post-period label freeze applies by default; newly recorded exact SEC financial metrics use {state?.financial_delay_days ?? 120} days. Existing freezes never change. Later crowd agreement is a proxy, not objective truth. Actual normalization time is retained; no historical backdating.</p>
    <div className="button-row"><label>Record kind<select disabled={busy} value={kind} onChange={e => void refresh(0, state?.as_of, e.target.value as typeof kind)}><option value="">All records</option><option value="claim">Claims only</option><option value="objective">Measurements only</option></select></label><button type="button" className="secondary" disabled={busy} onClick={() => void refresh()}>Refresh journal</button></div>
    <p>{state && `Known at ${dateLabel(state.as_of)}`}</p>
    <Table headers={['State / target', 'Value', 'Source', 'Evidence', 'Known / freeze', 'Evaluation']} rows={(state?.records ?? []).map(r => [
      `${r.scope} · ${r.entity} · ${r.factor}/${r.metric} · ${r.period_start} – ${r.period_end} (exclusive)`,
      <span>{r.value} {r.unit} <button type="button" className="secondary" disabled={busy} onClick={() => void inspectEstimate(r)}>Estimate</button></span>, <button type="button" disabled={busy} onClick={() => void inspect(r.source)}>{r.source}</button>,
      `${r.evidence} · “${r.quote}”`, `${dateLabel(r.known)} / ${dateLabel(r.freeze)}`,
      r.kind === 'objective' ? 'Measured outcome' : `${r.status}${r.evaluation?.label ? ` · label ${r.evaluation.label.value}, spread ${r.evaluation.label.spread}, ${r.evaluation.label.contributors.length} contributor(s), absolute error ${r.evaluation.error?.absolute_error.toPrecision(4) ?? '—'}` : ''}`
    ])}/>
    <div className="actions"><button type="button" disabled={busy || offset === 0} onClick={() => void refresh(Math.max(0, offset - 50), state?.as_of)}>Previous</button><button type="button" disabled={busy || !state?.has_more} onClick={() => void refresh(offset + 50, state?.as_of)}>Next</button></div>
    <button type="button" className="secondary" disabled={busy || !state} onClick={() => void inspectAccuracy()}>Aggregate forecast accuracy</button>
    {accuracyPage && <><h3>Aggregate forecast accuracy</h3>
      <p className="muted">One frozen estimate per exact target, captured at least seven days before period start and no more than 30 days before that deadline. Objective labels only; no mixing of units or repeated daily samples. Mean and reputation-weighted mean are retrospective replays using the same frozen inputs and only previously resolved errors. Not prospective weighted predictions.</p>
      <p>Journal: {accuracyPage.inventory.journal_status} · reviewed claims {accuracyPage.inventory.claim_records} across {accuracyPage.inventory.claim_targets} targets · objective records {accuracyPage.inventory.objective_records} across {accuracyPage.inventory.objective_targets} targets · exact target overlap {accuracyPage.inventory.exact_overlap_targets}.</p>
      <p>Frozen records {accuracyPage.inventory.snapshot_records} across {accuracyPage.inventory.snapshot_targets} targets · claim targets without any snapshot {accuracyPage.inventory.claim_targets_without_snapshot}. Counts are not eligible evaluation samples.</p>
      {accuracyPage.inventory.claim_records === 0 && <p>Review evidence and normalize supported claims in the journal below. Objective acquisition alone does not create forecasts.</p>}
      {accuracyPage.inventory.claim_records > 0 && accuracyPage.inventory.snapshot_targets === 0 && <p>No snapshots at this cutoff. Check the worker and use future claim periods; missed captures are not backfilled.</p>}
      {accuracyPage.inventory.objective_records === 0 && <p>No objective records at this cutoff. Review free fact schedules in Sources and verify exact target coverage.</p>}
      <Table headers={['Target / period / unit', 'Capture', 'Median', 'Objective label', 'Median error', 'Equal mean error', 'Weighted mean error', 'Status']} rows={accuracyPage.records.map(r => [
        `${r.target.scope} · ${r.target.entity} · ${r.target.factor}/${r.target.metric} · ${r.target.period_start} – ${r.target.period_end} · ${r.target.unit}`,
        r.captured ? dateLabel(r.captured) : '—', r.prediction ?? '—', r.label ?? '—', r.absolute_error?.toPrecision(4) ?? '—', r.comparison?.equal_mean_absolute_error?.toPrecision(4) ?? '—', r.comparison?.weighted_mean_absolute_error?.toPrecision(4) ?? '—', `${r.status}${r.comparison ? ` / ${r.comparison.status}` : ''}`
      ])}/><div className="actions"><button type="button" disabled={busy || accuracyOffset === 0} onClick={() => void inspectAccuracy(Math.max(0, accuracyOffset - 50))}>Previous</button><button type="button" disabled={busy || !accuracyPage.has_more} onClick={() => void inspectAccuracy(accuracyOffset + 50)}>Next</button></div>
    </>}
    {estimate && <><h3>Unweighted state estimate: {estimate.target}</h3>
      {estimate.estimate ? <><p>Median {estimate.estimate.median}, range {estimate.estimate.spread}, {estimate.estimate.contributors.length} independent groups from {estimate.estimate.claims} claims. No validated predictive weights.</p><Table headers={["Contributor", "Evidence ID"]} rows={estimate.estimate.contributors.map((source, i) => [source, estimate.estimate!.evidence_ids[i]])}/></> : <p>No eligible source claims.</p>}
      <h4>Objective measurement at selected cutoff</h4>{estimate.measurement.observation ? <p>{estimate.measurement.observation.value} · {estimate.measurement.observation.source} · known {dateLabel(estimate.measurement.observation.known_at)} · evidence {estimate.measurement.observation.evidence_id}</p> : <p>No usable objective measurement ({estimate.measurement.status}).</p>}
      <p className="muted">Actual reported value for the same metric, period and unit. Separate from crowd estimates and frozen evaluation labels.</p>
      <h4>Objective forecast evaluation</h4><p>{estimate.accuracy.status} · deadline {dateLabel(estimate.accuracy.deadline)}{estimate.accuracy.captured ? ` · capture ${dateLabel(estimate.accuracy.captured)}` : ''}{estimate.accuracy.prediction !== undefined ? ` · estimate ${estimate.accuracy.prediction}` : ''}{estimate.accuracy.label !== undefined ? ` · objective ${estimate.accuracy.label} · absolute error ${estimate.accuracy.absolute_error?.toPrecision(4)}` : ''}</p>
      {estimate.accuracy.comparison && <><h4>Retrospective aggregation comparison</h4>
        <p>Equal mean {estimate.accuracy.comparison.equal_mean.toPrecision(4)} · weighted mean {estimate.accuracy.comparison.weighted_mean?.toPrecision(4) ?? '—'} · {estimate.accuracy.comparison.status}. Only prior comparable objective errors; not a trained model or an actual frozen weighted prediction.</p>
        <Table headers={['Source', 'Prior samples', 'MAE', 'Weight']} rows={(estimate.accuracy.comparison.weights ?? []).map(w => [w.source, w.samples, w.mae?.toPrecision(4) ?? '—', w.weight.toPrecision(4)])}/>
      </>}
      <h4>Frozen daily estimates (latest 30)</h4><p className="muted">First actual worker capture per UTC day for active targets. No backfilled days or price predictions.</p>
      <Table headers={['Captured', 'Median', 'Range', 'Independent contributors', 'Method / status']} rows={estimate.snapshots.map(s => [dateLabel(s.known), s.estimate?.median ?? '—', s.estimate?.spread ?? '—', s.estimate?.contributors.length ?? '—', `${s.method} / ${s.status}`])}/>
    </>}
    {reputation && <><h3>Historical accuracy: {reputation.source}</h3><p className="muted">Descriptive errors in original units; one sample per target/role/horizon/label kind. Not trained weights.</p><Table headers={['Scope / factor / metric', 'Unit', 'Role / available lead (days)', 'Label type / delay', 'Samples', 'MAE', 'Bias']} rows={reputation.groups.map(g => [`${g.scope}/${g.factor}/${g.metric} (${g.rubric})`, g.unit, `${g.timing} / ${g.horizon}`, `${g.label_kind} / ${g.delay_days} days`, g.samples, g.mae.toPrecision(4), g.bias.toPrecision(4)])}/>{reputation.has_more && <p>Showing the first 100 groups.</p>}</>}
    {offered && <div><p>Selected model draft: {offered.context}</p><button type="button" disabled={busy || draft !== null || !state} onClick={() => {
      if (!window.confirm('Replace unsaved journal form fields with this unverified draft?')) return;
      setReview(offered); setScope(offered.scope); setFactor(offered.factor);
      setId(crypto.randomUUID()); setFormVersion(v => v + 1);
      if (editor.current) { editor.current.open = true; editor.current.scrollIntoView({block: 'nearest'}); }
    }}>Load draft for review</button></div>}
    <details ref={editor}><summary>Normalize reviewed evidence</summary><p>Copy the evidence ID and exact quote from Intelligence or a model draft. For exact SEC measures use the metric keys in docs/OBJECTIVE_DATA.md, currency in millions, and the actual filing period (end exclusive). Use lowercase canonical identifiers for source, group, evidence cluster and metric; use the same group for common ownership and the same cluster for the same underlying story. Author time is optional and must match verified evidence publication in UTC. Do not attribute a quoted speaker to the publisher without checking.</p>
      {review && <p className="muted">Draft: {review.context}. Suggested period: {review.period ? `${review.period.start} – ${review.period.end} (${review.period.basis})` : 'unresolved'}. Suggested numeric span: {review.number ? `${review.number.value} ${review.number.unit} (${review.number.basis})` : 'unresolved'}. Confirm meaning, sign, identities and units independently. Nothing is automatically accepted.</p>}
      <form key={formVersion} className="controls" onSubmit={save}><fieldset disabled={busy || draft !== null || !state}>
        <label>Scope<select name="scope" value={scope} onChange={e => { setScope(e.target.value as Scope); setFactor(''); }}><option>global</option><option>industry</option><option>company</option></select></label>
        {scope === 'company' ? <label>Company<select name="entity" required defaultValue=""><option value="">Select company</option>{equities.map(r => <option key={r.instrument_id} value={r.instrument_id}>{r.symbol} · {r.venue}</option>)}</select></label> : <label>Region / industry ID<input name="entity" required maxLength={200} placeholder="canada or semiconductor"/></label>}
        <label>Factor<select name="factor" required value={factor} onChange={e => setFactor(e.target.value)}><option value="">Select factor</option>{Object.keys(state?.rubric[scope] ?? {}).map(f => <option key={f}>{f}</option>)}</select></label>
        <label>Metric ID<input name="metric" required maxLength={80} placeholder="retention_rate or rating"/></label>
        <label>Unit<input name="unit" required maxLength={80} defaultValue={review ? '' : 'ordinal_-2_2'}/></label>
        <label>Period start<input name="period_start" required type="date" defaultValue={review?.period?.start ?? ''}/></label><label>Period end (exclusive)<input name="period_end" required type="date" defaultValue={review?.period?.end ?? ''}/></label>
        <label>Record kind<select name="kind"><option value="claim">Source claim</option><option value="objective">Independent measured outcome</option></select></label>
        <label>Value<input name="value" required type="number" step="any"/></label>
        <label>Verified source ID<input name="source" required maxLength={200} placeholder="publisher:account"/></label>
        <label>Independent group ID<input name="group" required maxLength={200}/></label>
        <label>Shared evidence cluster ID<input name="evidence_cluster" required maxLength={200}/></label>
        <label>Evidence ID<input name="evidence" required defaultValue={review?.evidence ?? ''}/></label>
        <label>Exact supporting quote<textarea name="quote" required maxLength={500} defaultValue={review?.quote ?? ''}/></label>
        <label>Verified author time (UTC, optional; leave empty for measurements)<input name="authored_at" placeholder="2026-11-27T15:00:00+00:00"/></label>
      </fieldset><div className="actions"><button disabled={busy || !state}>{draft ? 'Retry same record' : 'Review and save'}</button>{draft && <button type="button" disabled={busy} onClick={() => { if (window.confirm('Discard this retry draft?')) { setDraft(null); setId(crypto.randomUUID()); } }}>New draft</button>}</div></form>
    </details><p role="status">{notice}</p>
  </details></section>;
}
