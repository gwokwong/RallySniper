import type { IntradayWzqStatus, MarketStatus } from '@/api/monitor'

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
  if (!data || !market || market.status !== 'trading' || !data.enabled || data.error || data.gate)
    return []
  const date = normalizeDate(market.date)
  if (!date || normalizeDate(data.date) !== date) return []
  const marketTime = Date.parse(`${date}T${market.time}+08:00`) + elapsedMs
  // 两次刷新之间也要按盘中弱转强引擎的时段限制撤下提示。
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
      item.actionable &&
      item.stage === 'confirmed' &&
      Number.isFinite(age) &&
      age >= 0 &&
      age <= maxAgeMs
    )
  })
}
