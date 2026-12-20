// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import { useState } from 'react';
import type { FormEvent } from 'react';
import { api } from './api';
import type { Book, Registry } from './api';
import { Table, dateLabel, message } from './components';

type Report = { as_of: string; statement_at: string; matched: boolean; rows: { kind: string; key: string;
  ledger: string; statement: string; difference: string }[] };

export function ReconciliationView({ book, registry }: { book: Book; registry: Registry }) {
  const [cutoff, setCutoff] = useState(() => new Date().toISOString());
  const [known, setKnown] = useState('');
  const [content, setContent] = useState('kind,key,balance\n');
  const [report, setReport] = useState<Report | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function compare(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); setBusy(true); setReport(null); setError('');
    try {
      setReport(await api<Report>(`portfolio/${book.ledger}/${book.id}/reconcile`, {
        statement_at: cutoff, as_of: known || null, content, confirmed: true,
      }));
    } catch (err) { setError(message(err)); }
    finally { setBusy(false); }
  }
  return <section className="panel"><h2>Compare statement balances</h2>
    <p>Read-only comparison for {book.name}. Use a complete trade-date snapshot at the statement time, using entries known by the information cutoff (defaults to now). Omitted balances mean zero; use listing UUIDs for positions, currency codes for cash. This does not reconcile settlement, buying power or tax lots.</p>
    <form className="controls" onSubmit={compare}><fieldset disabled={busy}>
      <label>Statement time (ISO with offset)<input required value={cutoff} onChange={e => { setCutoff(e.target.value); setReport(null); }}/></label>
      <label>Information cutoff (optional, ISO with offset)<input value={known} onChange={e => { setKnown(e.target.value); setReport(null); }}/></label>
      <label>Complete balance CSV<textarea required rows={6} maxLength={200000} value={content} onChange={e => { setContent(e.target.value); setReport(null); }}/></label>
      <button>{busy ? 'Comparing…' : 'Compare balances'}</button>
    </fieldset></form>
    <details><summary>Registered listing IDs</summary><Table headers={['Symbol', 'Venue', 'Listing ID']} rows={registry.listings.map(l => [l.symbol, l.venue, <code>{l.listing_id}</code>])}/></details>
    {error && <p role="alert" className="error">{error}</p>}
    {report && <><p role="status">{report.matched ? 'All supplied/recorded balances match.' : 'Differences found. Review source transactions; no changes made.'} Statement: {dateLabel(report.statement_at)} · Known by: {dateLabel(report.as_of)}</p>
      <Table headers={['Kind', 'Currency / listing', 'Ledger', 'Statement', 'Statement − ledger']} rows={report.rows.map(r => [r.kind, registry.listings.find(l => l.listing_id === r.key)?.symbol ?? r.key, r.ledger, r.statement, r.difference])}/></>}
  </section>;
}
