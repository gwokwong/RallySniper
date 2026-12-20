import request from '@/utils/http'
import type {
  IntradayWzqStatus,
  MarketSignal,
  MarketStatus,
  NoticeItem,
  SellSignal,
  SentimentPanel
} from './monitor'

export interface ScreenFilter {
  main_board: boolean
  kcb: boolean
  cyb: boolean
  bj: boolean
  include_st: boolean
  min_price: number
  max_price: number
  turnover_max: number
  vp_combo_filter_enabled: boolean
}

export interface ScanSnapshot {
  running: boolean
  scanned: number
  candidates: number
  filtered_out: number
  last_scan: string | null
  last_duration: number
  scan_date: string | null
  outcome?: 'pending' | 'failed' | 'paused' | 'complete'
  note?: string
  warnings?: string[]
  run_mode?: string
  market_regime?: { date?: string; label?: string; bull?: boolean; degraded?: boolean }
  ignition?: {
    median?: number
    threshold?: number
    today_zt?: number | null
    size_tier?: 'full' | 'probe' | null
    size_tier_label?: string
    ignited?: boolean
  }
}

export interface IgnitionStatus {
  enabled: boolean
  state: {
    date: string | null
    confirmed: boolean
    confirmed_time: string | null
    collapsed: boolean
    today_zt: number | null
    tier: string | null
  }
}

export interface MonitorStatus {
  running: boolean
  enabled: boolean
  last_scan: string | null
  interval: number
  email_configured: boolean
}

export interface SellStatus {
  enabled: boolean
  holdings: string[]
  last_scan: string | null
  scan_date?: string
  checked_count?: number
}

export interface TdxSnapshot {
  date: string
  window?: number
  computing?: boolean
  signals: Record<string, { signal: string; days_ago: number }[]>
}

export interface ScreenKline {
  date: string
  close: number | null
  ma20: number | null
}

export interface ScreenPicks {
  date: string | null
  label?: string
  n_strat?: number
  n_dip?: number
  n_tech?: number
  stocks: {
    code: string
    name: string
    signal: string
    price: number
    pct: number
    vr: number | null
    turnover: number | null
    quote_time?: string
    pool?: 'strategy' | 'dip' | 'technical'
    band?: string
    absorb?: string
    absorb_gain?: number
    box_top_note?: string
    fanbao_note?: string
    conflict_note?: string
  }[]
}

export interface HoldingQuote {
  code: string
  name: string
  price: number | null
  change_pct: number | null
  quote_time?: string | null
  quote_status: 'live' | 'lunch' | 'close' | 'stale'
}

const quiet = { showErrorMessage: false, timeout: 20000 }

export const screenApi = {
  market: () => request.get<MarketStatus>({ ...quiet, url: '/api/market/status' }),
  ignition: () => request.get<IgnitionStatus>({ ...quiet, url: '/api/ignition/status' }),
  scan: () =>
    request.get<{
      snapshot: ScanSnapshot
      signals: MarketSignal[]
      strategies: string[]
      interval_seconds: number
      market_filter: ScreenFilter
      run_mode: string
    }>({
      ...quiet,
      url: '/api/market/signals?screen=true'
    }),
  progress: (screen: boolean) =>
    request.get<{ scan: ScanSnapshot }>({
      ...quiet,
      url: '/api/market/scan-status?screen=' + screen
    }),
  monitor: () => request.get<MonitorStatus>({ ...quiet, url: '/api/monitor/status' }),
  picks: () => request.get<ScreenPicks>({ ...quiet, url: '/api/tailpick' }),
  sell: () =>
    request.get<{ signals: SellSignal[] }>({ ...quiet, url: '/api/sell/signals?screen=true' }),
  sellStatus: () => request.get<SellStatus>({ ...quiet, url: '/api/sell/status' }),
  holdings: () => request.get<{ rows: HoldingQuote[] }>({ ...quiet, url: '/api/holdings' }),
  intraday: () =>
    request.get<IntradayWzqStatus>({ ...quiet, url: '/api/wzq/intraday?screen=true' }),
  sentiment: () => request.get<SentimentPanel>({ ...quiet, url: '/api/sentiment/panel' }),
  tdx: () => request.get<TdxSnapshot>({ ...quiet, url: '/api/tdx/latest' }),
  notices: () =>
    request.get<{ items: NoticeItem[] }>({
      ...quiet,
      url: '/api/notifications',
      params: { limit: 12 }
    }),
  kline: (code: string) =>
    request.get<{ rows: ScreenKline[] }>({
      ...quiet,
      url: `/api/stock/kline/${code}`,
      params: { days: 60 }
    }),
  runScan: (screen: boolean) =>
    request.post<{
      success: boolean
      reason?: string
      error?: string
      note?: string
      paused_by_ignition?: boolean
      paused_by_regime?: boolean
    }>({
      showErrorMessage: false,
      url: '/api/market/scan?push=false&screen=' + screen,
      timeout: 180000
    })
}
