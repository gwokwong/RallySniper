import request from '@/utils/http'
import type {
  IntradayWzqStatus,
  MarketSignal,
  MarketStatus,
  NoticeItem,
  SellSignal,
  SentimentPanel
} from './monitor'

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
    today_zt?: number
    size_tier_label?: string
    ignited?: boolean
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

const quiet = { showErrorMessage: false, timeout: 20000 }

export const screenApi = {
  market: () => request.get<MarketStatus>({ ...quiet, url: '/api/market/status' }),
  scan: () =>
    request.get<{
      snapshot: ScanSnapshot
      signals: MarketSignal[]
      strategies: string[]
      run_mode: string
    }>({
      ...quiet,
      url: '/api/market/signals'
    }),
  progress: () => request.get<{ scan: ScanSnapshot }>({ ...quiet, url: '/api/market/scan-status' }),
  monitor: () => request.get<MonitorStatus>({ ...quiet, url: '/api/monitor/status' }),
  sell: () => request.get<{ signals: SellSignal[] }>({ ...quiet, url: '/api/sell/signals' }),
  sellStatus: () => request.get<SellStatus>({ ...quiet, url: '/api/sell/status' }),
  intraday: () => request.get<IntradayWzqStatus>({ ...quiet, url: '/api/wzq/intraday' }),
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
  runScan: () =>
    request.post<{
      success: boolean
      reason?: string
      error?: string
      note?: string
      paused_by_ignition?: boolean
      paused_by_regime?: boolean
    }>({
      showErrorMessage: false,
      url: '/api/market/scan?push=false',
      timeout: 180000
    })
}
