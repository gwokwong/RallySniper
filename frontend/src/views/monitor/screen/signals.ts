import type { IntradayWzqStatus, MarketStatus, MarketSignal, SellSignal } from '@/api/monitor'
import type {
  HoldingQuote,
  IgnitionStatus,
  ScanSnapshot,
  ScreenPicks,
  ScreenKline,
  SellStatus
} from '@/api/screen'

export const normalizeDate = (value?: string | null) => {
  const compact = (value || '').slice(0, 10).replace(/-/g, '')
  return /^[0-9]{8}$/.test(compact)
    ? `${compact.slice(0, 4)}-${compact.slice(4, 6)}-${compact.slice(6, 8)}`
    : ''
}

export function refreshDelay(market: MarketStatus | null, elapsedMs: number) {
  if (market?.status === 'trading') return 30_000
  const idle = 15 * 60_000
  if (market?.status !== 'pre_open' && market?.status !== 'lunch') return idle

  // 用服务端的上海时间对齐开盘，扣除等待其他接口的时间。
  const open = market.status === 'pre_open' ? '09:30:00' : '13:00:00'
  const at = (time: string) => Date.parse(`${market.date}T${time}+08:00`)
  const untilOpen = at(open) - at(market.time)
  return untilOpen > 0 ? Math.min(idle, Math.max(0, untilOpen - elapsedMs)) : idle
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

export type Candidate = Pick<
  MarketSignal,
  | 'code'
  | 'name'
  | 'date'
  | 'quote_time'
  | 'strategy'
  | 'price'
  | 'change_pct'
  | 'volume_ratio'
  | 'turnover'
  | 'stage'
  | 'stage_label'
  | 'reasons'
  | 'defense'
  | 'sealed'
  | 'limit_price'
> & { box_top_note?: string; fanbao_note?: string; conflict_note?: string }

export function observationItems(picks: ScreenPicks | null, date: string): Candidate[] {
  const day = normalizeDate(date)
  if (!day || !picks || normalizeDate(picks.date) !== day) return []
  const seen = new Set<string>()
  const rows: Candidate[] = []
  for (const s of picks.stocks) {
    if (seen.has(s.code) || normalizeDate(s.quote_time?.slice(0, 8)) !== day) continue
    seen.add(s.code)
    const tech = s.pool === 'technical'
    const dip = s.pool === 'dip'
    rows.push({
      code: s.code,
      name: s.name,
      date: day,
      quote_time: s.quote_time,
      strategy: s.signal,
      price: s.price,
      change_pct: s.pct,
      volume_ratio: s.vr,
      turnover: s.turnover,
      stage: 'watch',
      // 与尾盘邮件口径一致：策略命中/水下爆量为可执行档，技术补位负期望仅观察
      stage_label: tech ? '技术补位·仅观察' : dip ? '水下爆量低吸' : '策略命中',
      box_top_note: s.box_top_note,
      reasons: [
        (picks.label || '同日优选') + ' · ' + s.signal
        + (tech ? ` · ${s.band || '核心'}档 · 裸档负期望，仅观察`
          : dip ? ' · 水下+量比≥2.5+站上分时均价 · 当日回测+3.65%/胜率73%，收盘前确认'
            : ' · 策略命中')
        + (s.absorb ? ` · ⭐强承接${s.absorb}(脱离开盘${s.absorb_gain}%)` : '')
        + (s.box_top_note ? ` · ${s.box_top_note}` : '')
        + (s.fanbao_note ? ` · ${s.fanbao_note}` : '')
        + (s.conflict_note ? ` · ${s.conflict_note}` : '')
        + (String(s.signal).includes('鬼手抄底')
          ? ' · ⭐鬼手抄底(次日开盘买T+1回测71.8%/+5.82%；小市值<2亿双段正、≥10亿验证段转负仅小仓)'
          : '')
      ]
    })
  }
  return rows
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

export function chartAtScan(bars: ScreenKline[], selected: Candidate, previousDate?: string) {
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

export function quoteTime(value?: string | null) {
  return (
    value
      ?.match(/^\d{8}(\d{2})(\d{2})(\d{2})$/)
      ?.slice(1)
      .join(':') || ''
  )
}

export function breadthLabel(
  scan: ScanSnapshot | null,
  watch: IgnitionStatus | null,
  date: string
) {
  const state = watch?.state
  const confirmed = date && watch?.enabled && state?.confirmed && normalizeDate(state.date) === date
  const labels: string[] = []
  const ign = scan?.ignition
  if (
    scan?.last_scan &&
    !scan.running &&
    (scan.outcome === 'complete' || scan.outcome === 'paused')
  ) {
    if (ign?.size_tier) {
      const name = ign.size_tier === 'probe' ? '试错档' : '全仓档'
      const active = scan.outcome === 'complete' && ign.ignited && !(confirmed && state.collapsed)
      labels.push(`扫描广度 · ${active && ign.size_tier_label ? ign.size_tier_label : name}`)
    } else if (ign?.ignited || scan.warnings?.includes('涨停广度'))
      labels.push('扫描广度 · 档位未知')
  }
  if (confirmed) {
    const tier = state.today_zt && state.tier ? state.tier : '档位未知'
    labels.push(
      `${state.confirmed_time || ''} 点火确认 · ${tier}${state.collapsed ? '（已退潮）' : ''}`
    )
  }
  return labels.join(' / ')
}

export function holdingRows(rows: HoldingQuote[], market: MarketStatus | null, elapsedMs: number) {
  const date = normalizeDate(market?.scan_date)
  const time = Date.parse(`${market?.date}T${market?.time}+08:00`) + elapsedMs
  return rows.map((row) => {
    const stamp = row.quote_time || ''
    const clock = quoteTime(stamp)
    if (
      date &&
      clock &&
      normalizeDate(stamp.slice(0, 8)) === date &&
      row.price != null &&
      row.price > 0
    ) {
      if (row.quote_status === 'close' && date === normalizeDate(market?.close_date)) return row
      if (
        row.quote_status === 'lunch' &&
        market?.status === 'lunch' &&
        time < Date.parse(`${date}T13:00:00+08:00`)
      )
        return row
      if (row.quote_status === 'live' && market?.status === 'trading') {
        const age = time - Date.parse(`${date}T${clock}+08:00`)
        const end = clock < '12:00:00' ? '11:30:00' : '15:00:00'
        if (age >= 0 && age <= 90000 && time <= Date.parse(`${date}T${end}+08:00`)) return row
      }
    }
    return {
      ...row,
      price: null,
      change_pct: null,
      quote_time: null,
      quote_status: 'stale' as const
    }
  })
}

function continuousTime(market: MarketStatus | null, elapsedMs: number) {
  if (market?.status !== 'trading') return null
  const at = (time: string) => Date.parse(`${market.date}T${time}+08:00`)
  const now = at(market.time) + elapsedMs
  const open = at(now >= at('13:00:00') ? '13:00:00' : '09:30:00')
  const close = at(now >= at('13:00:00') ? '14:57:00' : '11:30:00')
  return now >= open && now < close ? { now, open } : null
}

export function scanDue(
  market: MarketStatus | null,
  elapsedMs: number,
  sinceScan: number,
  seconds: number
) {
  return !!continuousTime(market, elapsedMs) && (sinceScan === 0 || sinceScan >= seconds * 1000)
}

export function liveEntries(rows: MarketSignal[], market: MarketStatus | null, elapsedMs: number) {
  const session = continuousTime(market, elapsedMs)
  if (!session || !market) return []
  return rows.filter((s) => {
    if (s.stage !== 'trigger' || s.sealed !== false || !s.defense || s.price < s.defense)
      return false
    const stamp = s.quote_time || ''
    if (normalizeDate(stamp.slice(0, 8)) !== market.date) return false
    const time = Date.parse(`${market.date}T${quoteTime(stamp)}+08:00`)
    return time >= session.open && time <= session.now && session.now - time <= 90000
  })
}
