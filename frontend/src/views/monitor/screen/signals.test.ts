import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  activeBuyItems,
  normalizeDate,
  scanItems,
  riskItems,
  chartAtScan,
  riskScanComplete
} from './signals'
import { demoIntraday, demoSignals, demoSnapshot, demoSell } from './demo'
import type { MarketStatus } from '@/api/monitor'

const market: MarketStatus = {
  status: 'trading',
  label: '交易中',
  date: '2026-12-11',
  time: '10:36:30',
  timezone: 'Asia/Shanghai'
}

test('accepts compact and ISO dates, rejects missing dates', () => {
  assert.equal(normalizeDate('20261211'), '2026-12-11')
  assert.equal(normalizeDate('2026-12-11T10:36:28+08:00'), '2026-12-11')
  assert.equal(normalizeDate(null), '')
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
