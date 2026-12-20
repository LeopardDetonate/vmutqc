// 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
export type Book = { id: string; name: string; ledger: 'manual' | 'simulated' };
export type Overview = { as_of: string; portfolios: Book[]; series_count: number };
export type Series = { dataset: string; listing_id: string; provider_symbol: string | null;
  observed_at: string; close: number | null; end: string | null };
export type Bar = { end: string; available_at: string; open: number; high: number;
  low: number; close: number; volume: number };
export type History = { dataset: string; listing_id: string; start: string; end: string; as_of: string; fingerprint: string; bars: Bar[] };
export type Entry = Record<string, string>;
export type Simulation = { synthetic: boolean; currency: string; initial_cash: string;
  points: { at: string; equity: string }[];
  attempts: { decision: string; at: string; target: string; status: string; quantity: string | null }[];
  pending: string | null };
export type Reference = { listing_id: string; instrument_id: string; symbol: string;
  venue: string; currency: string; asset_class: 'equity' | 'etf' };
export type ProviderMapping = { listing_id: string; symbol: string };
export type Registry = { listings: Reference[]; watchlists: Record<string, string[]> };
export type Snapshot = { as_of: string; stress?: { shock_bps: number; totals: Record<string, string>; changes: Record<string, string> }; cad_valuation?: CadValue; fx_error?: string; cash: Record<string, string>;
  positions: { listing_id: string; instrument_id: string; symbol: string; venue: string; currency: string; quantity: string }[];
  valuation: null | { dataset: string; totals: Record<string, string>;
    gross_exposure: Record<string, string>;
    exposures: { listing_id: string; currency: string; value: string; gross_percent: string | null }[];
    marks: { listing_id: string; close: number; end: string; available_at: string }[] };
};

export async function api<T>(path: string, body?: object): Promise<T> {
  const response = await fetch(`/api/${path}`, body === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Quant-Workspace': '1' },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    const detail = payload && typeof payload === 'object' && 'detail' in payload ? payload.detail : null;
    throw new Error(typeof detail === 'string' ? detail : `Request failed (${response.status})`);
  }
  return await response.json() as T;
}

export type OperationsStatus = { watchlist: string; mapped: number; members: number;
  key_configured: boolean; used: number; limit: number; as_of: string;
  heartbeat: string | null; status: string; backup_status: string; backups: string[];
  public_sources: { source: 'boc-fx' | 'boc-press'; enabled: boolean; interval_minutes: number; attempt: string | null; status: string }[];
  requests: { provider: string; listing_id: string; started_at: string;
    status: string; inserted: number | null }[] };

export type CloseComparison = { as_of: string; rows: {
  start: string; end: string; reference_close: number | null; candidate_close: number | null;
  reference_known_at: string | null; candidate_known_at: string | null;
  difference_bps: string | null; flagged: boolean;
}[] };

export type FxRate = { source: string; currency: string; rate: string; at: string; available_at: string };
export type FxState = { sources: string[]; as_of: string; rates: FxRate[] };
export type CadValue = { stress?: { shock_bps: number; total: string; change: string }; total: string; source: string; rates: FxRate[]; gross_holdings: string;
  holdings: { key: string; value: string; gross_percent: string | null }[] };
export type PortfolioSummary = { as_of: string; ledger: Book['ledger']; dataset: string;
  books: { id: string; name: string; native: Record<string, string> }[];
  native: Record<string, string>; cad_valuation?: CadValue; fx_error?: string; labels: Record<string, string> };
export type PortfolioRun = { currency: string; initial_cash: string; total_return: string; max_drawdown: string;
  points: { at: string; equity: string; cash: string; drawdown: string; quantities: Record<string, string> }[];
  attempts: { decision_at: string; at: string; status: string; fills: { symbol: string; quantity: string; price: string; fee: string }[] }[];
  pending: boolean };
export type ResearchRun = { name?: string; status?: 'complete' | 'failed'; error?: string;
  synthetic: boolean; strategy?: PortfolioRun; benchmark?: PortfolioRun;
  created_at?: string; inputs?: { name: string; fingerprint: string; listing_id: string; dataset: string }[];
  parameters?: Record<string, unknown> };
export type Information = { id: string; source: string; title: string; url: string; notes: string;
  published_at: string | null; available_at: string; listings: string[]; priority: 'routine' | 'material' | 'urgent';
  review_id?: string; reviewed_at?: string; review_note?: string; reported_byline?: string; candidate_companies?: Record<string, string[]> };
export type InformationState = { as_of: string; items: Information[]; offset: number; has_more: boolean; held: Record<string, { name: string; ledger: string }[]> };
