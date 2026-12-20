// 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
import type { ReactNode } from 'react';
import type { Series } from './api';

export const dateLabel = (value: string | null) => value ? value.replace('T', ' ').slice(0, 19) + ' UTC' : '—';
export const message = (error: unknown) => error instanceof Error ? error.message : 'Unexpected error';
export const seriesKey = (series: Series) => `${series.dataset}/${series.listing_id}`;
export const day = (offset = 0) => new Date(Date.now() + offset * 86400000).toISOString().slice(0, 10);

export function Table({ headers, rows }: { headers: string[]; rows: ReactNode[][] }) {
  if (!rows.length) return <p className="muted">No records to display.</p>;
  return <div className="table-wrap"><table><thead><tr>{headers.map(h => <th key={h}>{h}</th>)}</tr></thead>
    <tbody>{rows.map((row, i) => <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>)}</tbody></table></div>;
}
export function Metric({ label, value }: { label: string; value: ReactNode }) {
  return <div className="metric"><span>{label}</span><strong>{value}</strong></div>;
}
export function LinePlot({ values, dates, label, comparison }: { values: number[]; dates: string[]; label: string; comparison?: number[] }) {
  const all = comparison ? [...values, ...comparison] : values;
  if (!values.length || (comparison && comparison.length !== values.length) || all.some(value => !Number.isFinite(value))) return <p className="muted">No chartable observations.</p>;
  const low = Math.min(...all), high = Math.max(...all), span = high - low || 1;
  const points = (series: number[]) => series.map((value, i) => `${36 + i / Math.max(1, series.length - 1) * 680},${162 - (value - low) / span * 136}`).join(' ');
  return <svg className="chart" viewBox="0 0 750 210" role="img" aria-label={label}>
    {[26, 94, 162].map(y => <line key={y} x1="36" y1={y} x2="716" y2={y} stroke="var(--border)"/>)}
    {comparison && <polyline fill="none" stroke="var(--muted)" strokeDasharray="6 4" strokeWidth="2" points={points(comparison)}/>}
    <polyline fill="none" stroke="var(--accent)" strokeWidth="2.5" points={points(values)}/>
    {values.length === 1 && <circle cx="36" cy="162" r="4" fill="var(--accent)"/>}
    <text x="36" y="16">{high.toPrecision(5)}</text><text x="36" y="181">{low.toPrecision(5)}</text>
    <text x="36" y="203">{dates[0]?.slice(0, 10)}</text>
    <text x="716" y="203" textAnchor="end">{dates.at(-1)?.slice(0, 10)}</text>
  </svg>;
}
