import type { IntradayWzqStatus, MarketStatus, MarketSignal, SellSignal } from '@/api/monitor'
import type { ScanSnapshot, ScreenKline, SellStatus } from '@/api/screen'

export const normalizeDate = (value?: string | null) => {
  const compact = (value || '').slice(0, 10).replace(/-/g, '')
  return /^[0-9]{8}$/.test(compact)
    ? `${compact.slice(0, 4)}-${compact.slice(4, 6)}-${compact.slice(6, 8)}`
    : ''
}

export function activeBuyItems(
  data: IntradayWzqStatus | null,
  market: MarketStatus | null,
  elapsedMs = 0
) {
  if (
    !data ||
    !market ||
    market.status !== 'trading' ||
    !data.enabled ||
    !data.prepared ||
    data.error ||
    data.gate
  )
    return []
  const date = normalizeDate(market.date)
  if (!date || normalizeDate(data.date) !== date) return []
  const marketTime = Date.parse(`${date}T${market.time}+08:00`) + elapsedMs
  // 两次刷新之间也要按盘中弱转强引擎的时段限制撤下提示。
  const morningOpen = Date.parse(`${date}T09:30:00+08:00`)
  const morningClose = Date.parse(`${date}T11:30:00+08:00`)
  const afternoonOpen = Date.parse(`${date}T13:00:00+08:00`)
  const cutoff = Date.parse(`${date}T14:57:00+08:00`)
  if ((marketTime > morningClose && marketTime < afternoonOpen) || marketTime >= cutoff) return []
  const maxAgeMs = (data.rules?.quote_max_age ?? 60) * 1000
  return data.items.filter((item) => {
    const quote = (item.quote_time || '').replace(' ', 'T')
    const quoteTime = Date.parse(
      /[zZ]$|[+-][0-9]{2}:[0-9]{2}$/.test(quote) ? quote : `${quote}+08:00`
    )
    const age = marketTime - quoteTime
    return (
      quoteTime >= (marketTime >= afternoonOpen ? afternoonOpen : morningOpen) &&
      item.actionable &&
      item.stage === 'confirmed' &&
      Number.isFinite(age) &&
      age >= 0 &&
      age <= maxAgeMs
    )
  })
}

export function scanItems(
  rows: MarketSignal[],
  scan: ScanSnapshot | null,
  date: string,
  enabled: string[]
) {
  const target = normalizeDate(date)
  if (
    !target ||
    !scan?.last_scan ||
    scan.running ||
    scan.outcome !== 'complete' ||
    normalizeDate(scan.scan_date) !== target
  )
    return []
  return rows.filter((row) => normalizeDate(row.date) === target && enabled.includes(row.strategy))
}

function heldCodes(status: SellStatus) {
  return new Set(status.holdings.map((code) => code.replace(/\D/g, '').slice(-6).padStart(6, '0')))
}

export function riskItems(rows: SellSignal[], status: SellStatus | null, date: string) {
  if (!date || !status?.enabled) return []
  const held = heldCodes(status)
  return rows.filter((row) => normalizeDate(row.date) === date && held.has(row.code))
}

export function riskScanComplete(status: SellStatus | null, date: string) {
  if (
    !date ||
    !status?.enabled ||
    !status.holdings.length ||
    normalizeDate(status.scan_date) !== date
  )
    return false
  return heldCodes(status).size === status.checked_count
}

export function chartAtScan(bars: ScreenKline[], selected: MarketSignal, previousDate?: string) {
  const day = normalizeDate(selected.date)
  const rows = bars.filter((row) => normalizeDate(row.date) <= day)
  const last = normalizeDate(rows.at(-1)?.date)
  if (last && (last === day || last === normalizeDate(previousDate))) {
    if (last === day) rows.pop()
    const prices = rows
      .slice(-19)
      .map((row) => row.close)
      .filter((v): v is number => v != null && Number.isFinite(v))
    const ma20 =
      prices.length === 19
        ? Number((prices.reduce((sum, v) => sum + v, selected.price) / 20).toFixed(2))
        : null
    rows.push({ date: day, close: selected.price, ma20 })
  }
  return rows.slice(-60)
}

export function quoteTime(value?: string) {
  return (
    value
      ?.match(/^\d{8}(\d{2})(\d{2})(\d{2})$/)
      ?.slice(1)
      .join(':') || ''
  )
}
