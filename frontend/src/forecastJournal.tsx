// 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import { useEffect, useState } from 'react';
import { api } from './api';
import type { Information } from './api';
import { dateLabel, message, Table } from './components';

type Event = { id: string; category: string; question: string; due: string; known: string; outcome: boolean | null };
type Evaluation = { samples: number; weighted_brier: number | null; equal_brier: number | null; min_lead_days: number };
type Aggregate = { snapshots: { captured_at: string; weighted_probability: number | null; equal_probability: number | null }[]; as_of: string; weighted_probability: number | null; equal_probability: number | null;
  excluded_duplicates: number; claims: { source: string; probability: number; bucket: string;
    evidence: string; reliability: { samples: number; brier: number | null; weight: number } }[] };
const pct = (p: number | null) => p === null ? 'Unknown' : `${(100*p).toFixed(1)}%`;
export const factorLabel = (key: string) => key.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());

export function ForecastJournal({ instrument, definitions, evidence }: { instrument: string; definitions: Record<string, string>; evidence: Information[] }) {
  const path = `companies/${instrument}/forecasts`;
  const [events, setEvents] = useState<Event[]>([]);
  const [evaluation, setEvaluation] = useState<Evaluation | null>(null);
  const [category, setCategory] = useState('price_direction');
  const [question, setQuestion] = useState('');
  const [due, setDue] = useState('');
  const [eventId, setEventId] = useState(() => crypto.randomUUID());
  const [claimId, setClaimId] = useState(() => crypto.randomUUID());
  const [selected, setSelected] = useState('');
  const [source, setSource] = useState('');
  const [probability, setProbability] = useState('');
  const [support, setSupport] = useState('');
  const [outcome, setOutcome] = useState('true');
  const [resolution, setResolution] = useState('');
  const [aggregate, setAggregate] = useState<Aggregate | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [claimAttempted, setClaimAttempted] = useState(false);
  const [eventAttempted, setEventAttempted] = useState(false);
  const [version, setVersion] = useState(0);
  useEffect(() => { let active = true; void api<{events: Event[]; evaluation: Evaluation}>(path).then(x => { if (active) { setEvents(x.events); setEvaluation(x.evaluation); } }).catch(e => { if (active) setNotice(message(e)); }); return () => { active = false; }; }, [path, version]);
  useEffect(() => { let active = true; setAggregate(null); if (selected) void api<Aggregate>(`${path}/${selected}/aggregate`).then(x => { if (active) setAggregate(x); }).catch(e => { if (active) setNotice(message(e)); }); return () => { active = false; }; }, [path, selected, version]);
  const event = events.find(e => e.id === selected);
  const closed = event ? Date.parse(event.due) <= Date.now() : false;
  async function action(fn: () => Promise<void>) {
    if (busy) return; setBusy(true); setNotice('');
    try { await fn(); setVersion(v => v+1); setNotice('Recorded.'); }
    catch (err) { setNotice(`${message(err)}. Review before retrying.`); }
    finally { setBusy(false); }
  }
  return <section className="panel"><h2>Forecast and source accuracy journal</h2><p className="muted">Track explicit, objectively resolvable forecasts prospectively. Use a stable publisher or author identity, a probability actually supported by the source, and one deadline. Scores use prior resolved outcomes in the same category and lead-time bucket, not sentiment or popularity.</p>
    {evaluation && <p className="muted">Prospective comparison · {evaluation.samples} resolved events with a frozen snapshot at least {evaluation.min_lead_days} days before deadline. Weighted Brier: {evaluation.weighted_brier?.toFixed(3) ?? '—'} · equal-weight Brier: {evaluation.equal_brier?.toFixed(3) ?? '—'}. Lower is better; no performance claim from sparse samples.</p>}
    <details><summary>Create an objectively resolvable question</summary><form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Record this question and deadline permanently?')) return; setEventAttempted(true); void action(async () => { await api(path, { id: eventId, category, question, due: new Date(due).toISOString(), confirmed: true }); setEventId(crypto.randomUUID()); setEventAttempted(false); setQuestion(''); setDue(''); }); }}><fieldset disabled={busy || eventAttempted}><label>Category<select value={category} onChange={e => setCategory(e.target.value)}><option value="price_direction">Price direction</option>{Object.keys(definitions).filter(k => k !== 'price_direction').map(k => <option key={k} value={k}>{factorLabel(k)}</option>)}</select></label><label>Binary question and resolution rule<input required maxLength={500} value={question} onChange={e => setQuestion(e.target.value)} placeholder="What exactly would make this true?"/></label><label>Deadline<input required type="datetime-local" value={due} onChange={e => setDue(e.target.value)}/></label></fieldset><button disabled={busy}>{eventAttempted ? 'Retry event' : 'Create event'}</button>{eventAttempted && <button type="button" className="secondary" onClick={() => { setEventId(crypto.randomUUID()); setEventAttempted(false); }} disabled={busy}>New draft</button>}</form></details>
    <label>Forecast event<select value={selected} disabled={busy || (claimAttempted && !closed)} onChange={e => { setClaimAttempted(false); setSelected(e.target.value); setSupport(''); setResolution(''); setClaimId(crypto.randomUUID()); setAggregate(null); }}><option value="">Select event</option>{events.map(e => <option key={e.id} value={e.id}>{e.question} · {dateLabel(e.due)}</option>)}</select></label>
    {event && <><p>{event.question} · deadline {dateLabel(event.due)} · {event.outcome === null ? (closed ? 'Awaiting verified outcome' : 'Open') : `Resolved: ${event.outcome ? 'true' : 'false'}`}</p>
      {!closed && <form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Record this source forecast? Verify the source identity and explicit probability.')) return; setClaimAttempted(true); void action(async () => { await api(`${path}/${event.id}/claims`, { id: claimId, source, probability: Number(probability)/100, evidence: support, confirmed: true }); setClaimId(crypto.randomUUID()); setClaimAttempted(false); setProbability(''); setSupport(''); }); }}><fieldset disabled={busy || claimAttempted}><label>Stable source identity<input required maxLength={150} value={source} onChange={e => setSource(e.target.value)} placeholder="publisher:name or author:platform:id"/></label><label>Explicit probability (%)<input required type="number" min="0" max="100" step="0.1" value={probability} onChange={e => setProbability(e.target.value)}/></label><label>Evidence<select required value={support} onChange={e => setSupport(e.target.value)}><option value="">Select evidence</option>{evidence.map(x => <option key={x.id} value={x.id}>{x.source} · {x.title}</option>)}</select></label></fieldset><button disabled={busy}>{claimAttempted ? 'Retry forecast' : 'Record forecast'}</button>{claimAttempted && <button type="button" className="secondary" disabled={busy} onClick={() => { setClaimId(crypto.randomUUID()); setClaimAttempted(false); }}>New draft</button>}</form>}
      {closed && event.outcome === null && <form className="controls" onSubmit={e => { e.preventDefault(); if (!window.confirm('Confirm the actual outcome using the declared resolution rule? This label is immutable.')) return; void action(async () => { await api(`${path}/${event.id}/outcome`, { outcome: outcome === 'true', evidence: resolution, confirmed: true }); setResolution(''); }); }}><fieldset disabled={busy}><label>Verified outcome<select value={outcome} onChange={e => setOutcome(e.target.value)}><option value="true">True</option><option value="false">False</option></select></label><label>Evidence received after deadline<select required value={resolution} onChange={e => setResolution(e.target.value)}><option value="">Select evidence</option>{evidence.filter(x => Date.parse(x.available_at) >= Date.parse(event.due)).map(x => <option key={x.id} value={x.id}>{x.title}</option>)}</select></label><button>Resolve event</button></fieldset></form>}
      {aggregate && <><p>Weighted forecast: <strong>{pct(aggregate.weighted_probability)}</strong> · Equal-weight: {pct(aggregate.equal_probability)} · {aggregate.excluded_duplicates} duplicate(s) excluded. As of {dateLabel(aggregate.as_of)}.</p><Table headers={['Source', 'Probability', 'Lead time', 'Prior outcomes', 'Brier loss', 'Weight']} rows={aggregate.claims.map(c => [c.source, pct(c.probability), c.bucket, c.reliability.samples, c.reliability.brier?.toFixed(3) ?? '—', c.reliability.weight.toFixed(2)])}/><p className="muted">Regularized Brier baseline, not a calibrated price-return forecast. Unknown source accuracy starts at neutral weight.</p><details><summary>Frozen daily forecasts ({aggregate.snapshots.length})</summary><Table headers={['Captured', 'Weighted probability', 'Equal weight']} rows={aggregate.snapshots.map(x => [dateLabel(x.captured_at), pct(x.weighted_probability), pct(x.equal_probability)])}/></details></>}
    </>}
    <button className="secondary" disabled={busy} onClick={() => setVersion(v => v+1)}>Refresh journal</button><p role="status">{notice}</p></section>;
}
