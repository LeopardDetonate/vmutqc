import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Information, Registry } from './api';
import { dateLabel, message, Table } from './components';

import { ForecastJournal, factorLabel } from './forecastJournal';
import { StateJournal } from './stateJournal';
import type { ReviewSeed } from './stateJournal';

type Assessment = { id: string; factor: string; score: number | null; confidence: string | null;
  rationale: string; evidence_ids: string[]; available_at: string };
type Suggestion = { evidence: string; listing: string; known: string; model: string; model_digest: string; rubric: string; status: string; error_code?: string; schema_issues?: string[]; hints: { factor: string; impact: number; quote: string; rationale: string }[]; mentions?: { scope: string; factor: string; kind: string; timing: string; entity_text: string; speaker_text: string; time_text: string; value_text: string; quote: string }[]; identity_candidates?: {region?: string; reporting_prefix?: string}[]; normalization_candidates?: { period: {start: string; end: string; basis: string} | null; number: {value: number; unit: string; basis: string} | null }[] };
function draftStatus(s: Suggestion) {
  return [s.status, s.error_code, ...(s.schema_issues ?? [])].filter(Boolean).join(' · ');
}
function normalization(s: Suggestion, index: number) {
  const candidate = s.normalization_candidates?.[index];
  const identity = s.identity_candidates?.[index];
  const identities = [identity?.region && `region: ${identity.region}`, identity?.reporting_prefix && `reporting phrase: ${identity.reporting_prefix}`].filter(Boolean);
  const review = identities.length ? ` · Identity candidates (verify): ${identities.join('; ')}` : '';
  if (!candidate) return review;
  const parts = [candidate.period && `${candidate.period.start} – ${candidate.period.end} (exclusive; ${candidate.period.basis})`, candidate.number && `${candidate.number.value} ${candidate.number.unit} (${candidate.number.basis})`].filter(Boolean);
  return (parts.length ? ` · Draft candidates: ${parts.join('; ')}` : '') + review;
}
function mentionText(s: Suggestion, onReview: (seed: ReviewSeed) => void) {
  return (s.mentions ?? []).map((m, i) => {
    const context = `${m.scope} · ${factorLabel(m.factor)} · ${m.kind}/${m.timing}: ${m.entity_text}${m.speaker_text ? ' · speaker: ' + m.speaker_text : ''}${m.time_text ? ' · time: ' + m.time_text : ''}${m.value_text ? ' · value: ' + m.value_text : ''} — “${m.quote}”`;
    const scope = m.scope;
    return <div key={i}>{context}{normalization(s, i)} {s.status === 'complete' && (scope === 'global' || scope === 'industry' || scope === 'company') && <button type="button" className="secondary" onClick={() => onReview({scope, factor: m.factor, evidence: s.evidence, quote: m.quote, context, ...s.normalization_candidates?.[i]})}>Review claim</button>}</div>;
  });
}

type State = { as_of: string; assessments: Assessment[]; evidence: Information[]; definitions: Record<string, string>; suggestions: Suggestion[] };

function Aliases({ instrument }: { instrument: string }) {
  const [names, setNames] = useState('');
  const [notice, setNotice] = useState('');
  const [ready, setReady] = useState(false);
  useEffect(() => { void api<{names: string[]}>(`companies/${instrument}/aliases`).then(x => { setNames(x.names.join("\n")); setReady(true); }).catch(e => setNotice(message(e))); }, [instrument]);
  return <section className="panel"><details><summary>Configure company-name matching</summary><p className="muted">One verified public name or explicit cashtag per line. Matches on future captures are candidates only; review actual associations in Intelligence. Blank list disables matching.</p><form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm("Save company alias candidates for future evidence captures?")) return; setReady(false); void api(`companies/${instrument}/aliases`, { names: names.split("\n").map(x => x.trim()).filter(Boolean), confirmed: true }).then(() => setNotice("Aliases saved.")).catch(e => setNotice(message(e))).finally(() => setReady(true)); }}><fieldset disabled={!ready}><label>Company names / cashtags<textarea value={names} onChange={e => setNames(e.target.value)} rows={4} maxLength={1515}/></label><button>Save aliases</button></fieldset></form><p role="status">{notice}</p></details></section>;
}

type FinancialFeatures = { as_of: string; status: string; conflicts: number; has_more?: boolean;
  periods: { start: string; end: string; unit: string; ratios: Record<string, number>;
    measurements: Record<string, { value: number; known: string; source: string; evidence: string }> }[] };

function FinancialCard({ instrument }: { instrument: string }) {
  const [state, setState] = useState<FinancialFeatures | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [cutoff, setCutoff] = useState('');
  async function load() {
    setBusy(true); setError(''); setState(null);
    try {
      const query = new URLSearchParams();
      if (cutoff) query.set('as_of', new Date(cutoff).toISOString());
      setState(await api<FinancialFeatures>(`companies/${instrument}/financial-features?${query}`));
    }
    catch (e) { setError(message(e)); }
    finally { setBusy(false); }
  }
  return <section className="panel"><details><summary>Objective financial features</summary>
    <p className="muted">Exact captured reporting periods and currencies. Available measurements do not imply complete coverage. Missing ratios are not zero. No annualization, assumed quarters or mixed-source ratios. Ratios are not forecasts. Period end is exclusive.</p>
    <form className="controls" onSubmit={e => { e.preventDefault(); void load(); }}><fieldset disabled={busy}>
      <label>Knowledge cutoff (optional, local time)<input type="datetime-local" value={cutoff} onChange={e => { setCutoff(e.target.value); setState(null); setError(''); }}/></label>
      <button className="secondary">{busy ? 'Loading…' : 'Load / refresh measurements'}</button>
    </fieldset></form>
    {error && <p role="alert">{error}</p>}
    {state && <><p>{state.status === 'complete' ? 'Measurements available' : state.status} · known as of {dateLabel(state.as_of)} · conflicting targets excluded: {state.conflicts}{state.has_more ? ' · latest 24 periods only' : ''}</p>
    <Table headers={['Period', 'Unit', 'Financial measurements', 'Ratios']} rows={state.periods.map(p => [
      `${p.start} – ${p.end}`, p.unit,
      Object.entries(p.measurements).map(([key, v]) => <div key={key}>{factorLabel(key)}: {v.value.toLocaleString()} <small>({v.source}, {dateLabel(v.known)}, evidence {v.evidence})</small></div>),
      Object.entries(p.ratios).map(([key, value]) => <div key={key}>{factorLabel(key)}: {(value * 100).toFixed(2)}%</div>)
    ])}/></>}
  </details></section>;
}

function FactorCard({ instrument, onReview }: { instrument: string; onReview: (seed: ReviewSeed) => void }) {
  const [state, setState] = useState<State | null>(null);
  const [factor, setFactor] = useState('customer_satisfaction');
  const [score, setScore] = useState('');
  const [confidence, setConfidence] = useState('low');
  const [rationale, setRationale] = useState('');
  const [evidence, setEvidence] = useState<string[]>([]);
  const [id, setId] = useState(() => crypto.randomUUID());
  const [busy, setBusy] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [notice, setNotice] = useState('');
  const [version, setVersion] = useState(0);
  const path = `companies/${instrument}/factors`;
  useEffect(() => {
    let active = true;
    void api<State>(path).then(result => { if (active) setState(result); })
      .catch(err => { if (active) setNotice(message(err)); });
    return () => { active = false; };
  }, [path, version]);
  const factors = state?.definitions ?? {};
  const [newKey, setNewKey] = useState('');
  const [description, setDescription] = useState('');
  const latest = state?.assessments.find(a => a.factor === factor);
  function reset() {
    setId(crypto.randomUUID()); setAttempted(false); setScore(''); setConfidence('low');
    setRationale(''); setEvidence([]);
  }
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!state || busy || !rationale.trim() || (score !== '' && !evidence.length)) return;
    if (!window.confirm('Save this human assessment and its evidence references? No trade will occur.')) return;
    setBusy(true); setAttempted(true); setNotice('');
    try {
      await api(path, { id, previous_id: latest?.id ?? null, factor,
        score: score === '' ? null : Number(score), confidence: score === '' ? null : confidence,
        rationale, evidence_ids: evidence, confirmed: true });
      reset(); setState(null); setVersion(v => v + 1); setNotice('Assessment saved.');
    } catch (err) { setNotice(`${message(err)}. Retry the same draft or refresh before revising.`); }
    finally { setBusy(false); }
  }
  return <><section className="panel"><h2>Company factor profile</h2><p className="muted">Human estimates, not calibrated financial forecasts. Unknown is not neutral. No composite ranking or trading action. {state && `Known at ${dateLabel(state.as_of)}.`}</p>
    <Table headers={['Factor', 'Assessment', 'Confidence', 'Rationale', 'Known at', 'Evidence IDs']} rows={Object.keys(factors).map(f => {
      const a = state?.assessments.find(item => item.factor === f);
      return [factorLabel(f), a?.score ?? 'Unknown', a?.confidence ?? '—', a?.rationale ?? '—', dateLabel(a?.available_at ?? null), a?.evidence_ids.join(', ') || '—'];
    })}/></section>
    <section className="panel"><h2>Record or revise assessment</h2><p className="muted">First capture or link relevant information in Intelligence. Choose evidence below (latest 50 linked items). Rate current factor conditions: −2 strongly unfavourable, −1 unfavourable, 0 mixed/neutral, +1 favourable, +2 strongly favourable. Select unknown if evidence is insufficient. Include contrary evidence and explain your confidence.</p>
      <form className="controls" onSubmit={save}><fieldset disabled={busy || attempted || !state}>
        <label>Factor<select value={factor} onChange={e => setFactor(e.target.value)}>{Object.keys(factors).map(f => <option key={f} value={f}>{factorLabel(f)}</option>)}</select></label>
        <label>Assessment<select value={score} onChange={e => setScore(e.target.value)}><option value="">Unknown</option>{[-2,-1,0,1,2].map(n => <option key={n} value={n}>{n}</option>)}</select></label>
        {score !== '' && <label>Confidence<select value={confidence} onChange={e => setConfidence(e.target.value)}>{['low','medium','high'].map(c => <option key={c}>{c}</option>)}</select></label>}
        <label>Supporting or contrary evidence<select multiple value={evidence} onChange={e => setEvidence(Array.from(e.target.selectedOptions, o => o.value))}>{state?.evidence.map(item => <option key={item.id} value={item.id}>{item.source} · {item.title}</option>)}</select></label>
        <label>Reasoning and uncertainty<textarea required maxLength={2000} value={rationale} onChange={e => setRationale(e.target.value)}/></label>
      </fieldset><div className="actions"><button disabled={busy || !state || (score !== '' && (!evidence.length || evidence.length > 20))}>{attempted ? 'Retry same assessment' : 'Review and save'}</button><button type="button" className="secondary" disabled={busy} onClick={() => { if (attempted && !window.confirm('Discard draft and refresh saved assessments?')) return; reset(); setState(null); setVersion(v => v + 1); setNotice(''); }}>Refresh / new draft</button></div></form>
      <p role="status">{notice}</p></section>
    <section className="panel"><h2>Local model evidence drafts</h2><p className="muted">Automatic interpretation of permitted routed headlines. These are evidence-level suggestions, not accepted ratings or price forecasts. Review source text and uncertainty before using them.</p><Table headers={['Evidence ID', 'Model', 'Known at', 'Status', 'Factor hints', 'Unverified state mentions']} rows={(state?.suggestions ?? []).map(s => [s.evidence, s.model, dateLabel(s.known), draftStatus(s), s.hints.length ? s.hints.map(h => `${factorLabel(h.factor)} (${h.impact}): “${h.quote}” — ${h.rationale}`).join(' | ') : 'No supported hints', s.mentions?.length ? mentionText(s, onReview) : '—'])}/><button className="secondary" disabled={busy || attempted} onClick={() => setVersion(v => v+1)}>Refresh model drafts</button></section>
    {state && <ForecastJournal instrument={instrument} definitions={factors} evidence={state.evidence}/>}
    <section className="panel"><details><summary>Configure additional factors</summary><p>Definitions are immutable after creation. Use a new key for a different rubric. Keep the factor set small.</p><form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Add an immutable factor definition?')) return; setBusy(true); void api('company-factors/definitions', { key: newKey, description, confirmed: true }).then(() => { setNewKey(''); setDescription(''); setVersion(v => v+1); setNotice('Factor added.'); }).catch(err => setNotice(message(err))).finally(() => setBusy(false)); }}><fieldset disabled={busy || attempted}><label>Factor key<input required pattern="[a-z][a-z0-9_]{1,49}" value={newKey} onChange={e => setNewKey(e.target.value)} placeholder="product_adoption"/></label><label>Definition<textarea required maxLength={500} value={description} onChange={e => setDescription(e.target.value)}/></label><button>Add factor</button></fieldset></form></details></section></>;
}

function ScopedDrafts({ onReview }: { onReview: (seed: ReviewSeed) => void }) {
  type Scoped = { rubric_version: string; rubric: Record<string, Record<string, string>>; suggestions: Suggestion[] };
  const [state, setState] = useState<Scoped | null>(null);
  const [error, setError] = useState('');
  async function load() { setError(''); try { setState(await api<Scoped>('company-factors/scoped-drafts')); } catch (e) { setError(message(e)); } }
  useEffect(() => { void load(); }, []);
  return <section className="panel"><details><summary>Global, industry and unlinked company drafts</summary><p className="muted">Claims from explicitly permitted broad feeds. Quotes, temporal roles and named entities are candidates only; neither identity nor later outcomes are verified.</p><button className="secondary" onClick={() => void load()}>Refresh scoped drafts</button>{error && <p role="alert" className="error">{error}</p>}{state && <><p>Rubric: {state.rubric_version}</p><details><summary>State factor definitions</summary><Table headers={['Scope', 'Factor', 'Definition']} rows={Object.entries(state.rubric).flatMap(([scope, factors]) => Object.entries(factors).map(([factor, definition]) => [scope, factorLabel(factor), definition]))}/></details><Table headers={['Evidence ID', 'Known at', 'Status', 'Unverified claims']} rows={state.suggestions.map(s => [s.evidence, dateLabel(s.known), draftStatus(s), s.mentions?.length ? mentionText(s, onReview) : 'No supported claims'])}/></>}</details></section>;
}

function ModelSettings() {
  const [model, setModel] = useState(''); const [status, setStatus] = useState(''); const [busy, setBusy] = useState(false);
  async function load() { const x = await api<{name: string; status: string}>('company-factors/model'); setModel(x.name); setStatus(x.status); }
  useEffect(() => { void load().catch(e => setStatus(message(e))); }, []);
  return <section className="panel"><details><summary>Local intelligence automation</summary><p>Run Ollama on loopback with cloud features disabled. Install a local model separately. No automatic model downloads, external API or paid fallback. Only source routes explicitly permitted for model processing are eligible. Blank model pauses interpretation.</p><form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Confirm the local server has cloud disabled and the installed model is local-only?')) return; setBusy(true); void api('company-factors/model', { name: model, confirmed: true }).then(load).catch(e => setStatus(message(e))).finally(() => setBusy(false)); }}><fieldset disabled={busy}><label>Installed model tag<input value={model} onChange={e => setModel(e.target.value)} placeholder="local-model:tag"/></label><button>Save / pause</button><button type="button" className="secondary" onClick={() => void load().catch(e => setStatus(message(e)))}>Refresh status</button></fieldset></form><p role="status">{status}</p></details></section>;
}

export function CompanyFactors({ registry }: { registry: Registry }) {
  const [instrument, setInstrument] = useState('');
  const [offered, setOffered] = useState<ReviewSeed | null>(null);
  const equities = [...new Map(registry.listings.filter(r => r.asset_class === 'equity').map(r => [r.instrument_id, r])).values()];
  return <><ModelSettings/><ScopedDrafts onReview={setOffered}/><StateJournal registry={registry} offered={offered}/><section className="panel"><h2>Company assessments</h2><p className="muted">Registered equity instruments are provisional company identities. Multiple share classes may require issuer reconciliation later.</p><label>Equity<select value={instrument} onChange={e => setInstrument(e.target.value)}><option value="">Select equity</option>{equities.map(r => <option key={r.instrument_id} value={r.instrument_id}>{r.symbol} · {r.venue}</option>)}</select></label></section>
    {instrument && equities.some(r => r.instrument_id === instrument) && <><Aliases key={instrument + "-aliases"} instrument={instrument}/><FinancialCard key={instrument + "-financial"} instrument={instrument}/><FactorCard key={instrument} instrument={instrument} onReview={setOffered}/></>}</>;
}
