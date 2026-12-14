import assert from 'node:assert/strict'
import { test } from 'node:test'
import { activeBuyItems, normalizeDate } from './signals'
import { demoIntraday } from './demo'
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
