import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  activeBuyItems,
  scanDue,
  liveEntries,
  breadthLabel,
  holdingRows,
  normalizeDate,
  quoteTime,
  refreshDelay,
  scanItems,
  observationItems,
  riskItems,
  chartAtScan,
  riskScanComplete
} from './signals'
import { demoHoldings, demoIntraday, demoSignals, demoSnapshot, demoSell } from './demo'
import type { MarketStatus } from '@/api/monitor'
import type { ScreenPicks } from '@/api/screen'

const market: MarketStatus = {
  status: 'trading',
  label: '交易中',
  date: '2026-12-11',
  time: '10:36:30',
  timezone: 'Asia/Shanghai'
}

test('only trading sessions poll the dashboard every 30 seconds', () => {
  assert.equal(refreshDelay(market, 0), 30_000)
  for (const [status, time] of [
    ['pre_open', '08:00:00'],
    ['lunch', '12:00:00'],
    ['after_hours', '15:01:00'],
    ['closed', '09:29:55'],
    ['closed', '12:59:55']
  ]) {
    assert.equal(refreshDelay({ ...market, status, time }, 0), 900_000)
  }
  assert.equal(refreshDelay(null, 0), 900_000)
})

test('resume at the Shanghai opening even if another data source takes time', () => {
  const beforeOpen = { ...market, status: 'pre_open', time: '09:29:50' }
  const lunch = { ...market, status: 'lunch', time: '12:59:20' }
  assert.equal(refreshDelay(beforeOpen, 3000), 7000)
  assert.equal(refreshDelay(lunch, 5000), 35_000)
  assert.equal(refreshDelay(beforeOpen, 11_000), 0)
})

test('accepts compact and ISO dates, rejects missing dates', () => {
  assert.equal(normalizeDate('20261211'), '2026-12-11')
  assert.equal(normalizeDate('2026-12-11T10:36:28+08:00'), '2026-12-11')
  assert.equal(normalizeDate(null), '')
})

test('breadth survives warnings, but a paused scan cannot suggest opening a position', () => {
  const scan = {
    ...demoSnapshot,
    warnings: ['动量'],
    ignition: { ...demoSnapshot.ignition, size_tier_label: '试错档(建议1/4仓)' }
  }
  assert.match(breadthLabel(scan, null, market.date), /试错档.*1\/4/)
  assert.equal(breadthLabel({ ...scan, outcome: 'paused' }, null, market.date), '扫描广度 · 试错档')
  assert.equal(breadthLabel({ ...scan, running: true }, null, market.date), '')
  assert.equal(breadthLabel({ ...scan, outcome: 'failed' }, null, market.date), '')
  assert.match(
    breadthLabel({ ...scan, ignition: { ignited: true } }, null, market.date),
    /档位未知/
  )
})

test('confirmation has its own date and time, independent of the later scan', () => {
  const watch = {
    enabled: true,
    state: {
      date: '20261211',
      confirmed: true,
      confirmed_time: '10:12',
      collapsed: false,
      today_zt: 67,
      tier: '试错档'
    }
  }
  assert.equal(breadthLabel(null, watch, market.date), '10:12 点火确认 · 试错档')
  assert.equal(breadthLabel(null, watch, '2026-12-14'), '')
  const full = {
    ...demoSnapshot,
    ignition: { size_tier: 'full' as const, ignited: true, size_tier_label: '全仓档(广度普涨)' }
  }
  assert.match(breadthLabel(full, watch, market.date), /扫描广度.*全仓档.*10:12 点火确认.*试错档/)
  watch.state.collapsed = true
  assert.match(breadthLabel(full, watch, market.date), /已退潮/)
  watch.state.today_zt = 0
  assert.match(breadthLabel(null, watch, market.date), /档位未知/)
})

test('holding timestamps are readable, live prices expire even with refresh paused', () => {
  const trading = { ...market, scan_date: '20261211' }
  assert.equal(quoteTime(demoHoldings[0].quote_time), '10:36:28')
  assert.deepEqual(holdingRows(demoHoldings, trading, 88000), demoHoldings)
  for (const row of holdingRows(demoHoldings, trading, 88001)) {
    assert.equal(row.quote_status, 'stale')
    assert.equal(row.price, null)
    assert.equal(row.change_pct, null)
  }
  assert.equal(holdingRows(demoHoldings, { ...trading, scan_date: '20261214' }, 0)[0].price, null)
  assert.equal(holdingRows(demoHoldings, null, 0)[0].price, null)
  const lunch = { ...trading, status: 'lunch', time: '12:59:59' }
  const rows = [
    { ...demoHoldings[0], quote_status: 'lunch' as const, quote_time: '20261211113000' }
  ]
  assert.equal(holdingRows(rows, lunch, 0)[0].quote_status, 'lunch')
  assert.equal(holdingRows(rows, lunch, 1000)[0].quote_status, 'stale')
})

test('only current, fresh, actionable confirmed candidates are active', () => {
  assert.equal(activeBuyItems(demoIntraday, market).length, 1)
  const withTimezone = {
    ...demoIntraday,
    items: demoIntraday.items.map((item) => ({ ...item, quote_time: '2026-12-11T10:36:28+08:00' }))
  }
  assert.equal(activeBuyItems(withTimezone, market).length, 1)
  assert.equal(activeBuyItems(demoIntraday, { ...market, status: 'closed' }).length, 0)
  assert.equal(activeBuyItems(demoIntraday, { ...market, date: '2026-12-14' }).length, 0)
  assert.equal(activeBuyItems({ ...demoIntraday, enabled: false }, market).length, 0)
  assert.equal(activeBuyItems({ ...demoIntraday, gate: '闸门关闭' }, market).length, 0)
  assert.equal(activeBuyItems({ ...demoIntraday, error: '行情异常' }, market).length, 0)
  assert.equal(
    activeBuyItems(
      {
        ...demoIntraday,
        items: demoIntraday.items.map((item) => ({ ...item, actionable: false }))
      },
      market
    ).length,
    0
  )
  assert.equal(activeBuyItems(demoIntraday, { ...market, time: '10:40:00' }).length, 0)
  assert.equal(activeBuyItems(demoIntraday, market, 121000).length, 0)
  assert.equal(activeBuyItems(demoIntraday, { ...market, time: '10:30:00' }).length, 0)
})

test('expires at the backend quote age limit between refreshes', () => {
  assert.equal(activeBuyItems(demoIntraday, market, 58000).length, 1)
  assert.equal(activeBuyItems(demoIntraday, market, 58001).length, 0)
  const shorter = { ...demoIntraday, rules: { quote_max_age: 10 } }
  assert.equal(activeBuyItems(shorter, market, 8001).length, 0)
})

test('drops confirmed candidates as soon as the session ends', () => {
  for (const time of ['11:29:59', '14:56:59']) {
    const data = {
      ...demoIntraday,
      items: demoIntraday.items.map((item) => ({
        ...item,
        quote_time: `${market.date}T${time}+08:00`
      }))
    }
    assert.equal(activeBuyItems(data, { ...market, time }).length, 1)
    assert.equal(activeBuyItems(data, { ...market, time }, 2000).length, 0)
  }
})

test('only the current completed scan and enabled strategies supply candidates', () => {
  const rows = [demoSignals[0], demoSignals[2], { ...demoSignals[0], date: '20261210' }]
  const scan = { ...demoSnapshot, outcome: 'complete' as const }
  assert.deepEqual(scanItems(rows, scan, market.date, ['洗盘反包']), [demoSignals[0]])
  assert.deepEqual(scanItems(rows, scan, '20261214', ['洗盘反包']), [])
  assert.deepEqual(scanItems(rows, { ...scan, running: true }, market.date, ['洗盘反包']), [])
  assert.deepEqual(scanItems(rows, { ...scan, outcome: 'paused' }, market.date, ['洗盘反包']), [])
  assert.deepEqual(scanItems(rows, scan, market.date, []), [])
})

test('only today’s alerts on current holdings are counted', () => {
  const rows = [
    ...demoSell,
    { ...demoSell[0], code: '600001' },
    { ...demoSell[0], date: '20261210' }
  ]
  const status = { enabled: true, last_scan: '2026-12-11T10:36:00', holdings: ['300750'] }
  assert.deepEqual(riskItems(rows, status, market.date), demoSell)
  assert.deepEqual(riskItems(rows, { ...status, enabled: false }, market.date), [])
  assert.deepEqual(riskItems(rows, status, ''), [])
})

test('risk counter requires a current scan covering every configured holding', () => {
  const status = {
    enabled: true,
    last_scan: '2026-12-11T10:36:00',
    scan_date: market.date,
    checked_count: 2,
    holdings: ['000668', '600001']
  }
  assert.equal(riskScanComplete(status, market.date), true)
  assert.equal(riskScanComplete({ ...status, checked_count: 1 }, market.date), false)
  assert.equal(riskScanComplete({ ...status, scan_date: '2026-12-10' }, market.date), false)
  assert.equal(riskScanComplete({ ...status, enabled: false }, market.date), false)
  assert.equal(riskScanComplete({ ...status, holdings: [], checked_count: 0 }, market.date), false)
})

test('intraday confirmations require prepared data and an open session', () => {
  assert.equal(activeBuyItems({ ...demoIntraday, prepared: false }, market).length, 0)
  const pre = {
    ...demoIntraday,
    items: [{ ...demoIntraday.items[0], quote_time: '2026-12-11T09:29:59' }]
  }
  assert.equal(activeBuyItems(pre, { ...market, time: '09:30:01' }).length, 0)
  const lunch = { ...pre, items: [{ ...pre.items[0], quote_time: '2026-12-11T12:59:59' }] }
  assert.equal(activeBuyItems(lunch, { ...market, time: '13:00:01' }).length, 0)
})

test('chart uses the selected scan price and recomputes the last MA20 without mutating history', () => {
  const bars = Array.from({ length: 62 }, (_, i) => ({
    date: new Date(Date.UTC(2026, 9, i + 1)).toISOString().slice(0, 10),
    close: 10,
    ma20: 10
  }))
  bars.push({ date: market.date, close: 15, ma20: 10.25 })
  const rows = chartAtScan(bars, { ...demoSignals[0], price: 11 })
  assert.equal(rows.length, 60)
  assert.deepEqual(rows.at(-1), { date: market.date, close: 11, ma20: 10.05 })
  assert.equal(bars.at(-1)?.close, 15)
  assert.equal(chartAtScan(bars.slice(0, 1), demoSignals[0]).length, 1)
  const friday = bars.slice(0, -1).concat({ date: '2026-12-11', close: 10, ma20: 10 })
  const monday = { ...demoSignals[0], date: '20261214', price: 11 }
  const live = chartAtScan(friday, monday, '20261211')
  assert.equal(live.length, 60)
  assert.deepEqual(live.at(-1), { date: '2026-12-14', close: 11, ma20: 10.05 })
  assert.equal(chartAtScan(friday.slice(0, -1), monday, '20261211').at(-1)?.close, 10)
})

test('automatic scan follows configured interval and continuous trading hours', () => {
  assert.equal(scanDue(market, 0, 0, 300), true)
  assert.equal(scanDue(market, 0, 299999, 300), false)
  assert.equal(scanDue(market, 0, 300000, 300), true)
  assert.equal(scanDue(market, 0, 120000, 120), true)
  assert.equal(scanDue({ ...market, status: 'lunch' }, 0, 0, 300), false)
  assert.equal(scanDue({ ...market, time: '14:56:58' }, 3000, 0, 300), false)
  assert.equal(scanDue({ ...market, time: '11:29:58' }, 3000, 0, 300), false)
  assert.equal(scanDue(null, 0, 0, 300), false)
})

test('live entry levels exclude stale, sealed and unconfirmed signals', () => {
  const item = { ...demoSignals[0], quote_time: '20261211103610', sealed: false, defense: 10 }
  assert.deepEqual(liveEntries([item], market, 0), [item])
  for (const row of [
    { ...item, sealed: true },
    { ...item, stage: 'watch' },
    { ...item, quote_time: '20261211103000' },
    { ...item, quote_time: '20261211103700' },
    { ...item, quote_time: '20261210103610' },
    { ...item, defense: undefined }
  ]) {
    assert.deepEqual(liveEntries([row], market, 0), [])
  }
  assert.deepEqual(liveEntries([item], { ...market, status: 'lunch' }, 0), [])
  assert.deepEqual(liveEntries([item], market, 71000), [])
})

test('same-day picks stay observation-only, skip mismatched quotes and duplicates', () => {
  const stock = {
    code: '600001',
    name: '样本',
    price: 11,
    pct: 3,
    vr: 1,
    turnover: 5,
    quote_time: '20261211103610',
    signal: '技术补位',
    pool: 'technical' as const,
    band: '核心档',
    box_top_note: '⚠ 箱体上沿·未突破｜箱顶 11.20 元，距箱顶 1.82%'
  }
  const strat: ScreenPicks['stocks'][number] = {
    ...stock, code: '600003', pool: 'strategy', signal: '买进A', quote_time: '20261211104000'
  }
  const dip: ScreenPicks['stocks'][number] = {
    ...stock, code: '600004', pool: 'dip', signal: '水下爆量低吸', quote_time: '20261211104200'
  }
  const picks: ScreenPicks = {
    date: market.date,
    label: '明日候选',
    stocks: [stock, stock, { ...stock, code: '600002', quote_time: '20261210143500' }, strat, dip]
  }
  const rows = observationItems(picks, market.date)
  assert.equal(rows.length, 3)
  assert.equal(rows[0].stage, 'watch')
  // 与尾盘邮件口径一致：技术补位单独标注（负期望仅观察），策略命中独立档
  assert.equal(rows[0].stage_label, '技术补位·仅观察')
  assert.ok(rows[0].reasons[0].includes('负期望'))
  assert.equal(rows[0].box_top_note, stock.box_top_note)
  assert.ok(rows[0].reasons[0].includes('箱体上沿·未突破'))
  assert.equal(rows[1].stage_label, '策略命中')
  assert.equal(rows[1].change_pct, 3)
  // 水下爆量低吸为独立可执行档（正期望口径），不与策略/补位混档
  assert.equal(rows[2].stage_label, '水下爆量低吸')
  assert.ok(rows[2].reasons[0].includes('胜率73%'))
  assert.deepEqual(observationItems(picks, '20261214'), [])
  assert.deepEqual(observationItems(null, market.date), [])
})
