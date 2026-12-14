// 仅供用户主动进入演示模式时展示；从不作为接口失败时的回退数据。
import type { MarketSignal, IntradayWzqStatus, SellSignal, SentimentPanel } from '@/api/monitor'
import type { HoldingQuote, ScanSnapshot, ScreenKline } from '@/api/screen'

export const demoDate = '2026-12-11'
export const demoSnapshot: ScanSnapshot = {
  running: false,
  scanned: 486,
  candidates: 612,
  filtered_out: 126,
  last_scan: `${demoDate}T10:36:20`,
  last_duration: 86.4,
  scan_date: demoDate,
  outcome: 'complete',
  market_regime: { bull: true, label: '站上 MA20' },
  ignition: {
    ignited: true,
    median: 3.36,
    threshold: 3,
    today_zt: 67,
    size_tier: 'probe',
    size_tier_label: '试错档'
  }
}

export const demoSignals: MarketSignal[] = [
  ['002532', '天山铝业', '洗盘反包', 'trigger', '反包确认', 12.68, 6.2, 2.46, 8.32],
  ['600707', '彩虹股份', '洗盘反包', 'watch', '缩量观察', 8.26, 3.12, 1.35, 5.21],
  ['002155', '湖南黄金', '涨停回调', 'watch', '回踩观察', 26.35, 2.14, 1.18, 4.56],
  ['600580', '卧龙电驱', '洗盘反包', 'trigger', '反包确认', 28.72, 5.66, 2.12, 7.82],
  ['002050', '三花智控', '涨停回调', 'watch', '缩量观察', 35.48, -0.86, 0.76, 2.13],
  ['600879', '航天电子', '洗盘反包', 'watch', '等待确认', 14.92, 1.76, 1.06, 3.68]
].map(([code, name, strategy, stage, stage_label, price, change_pct, volume_ratio, turnover]) => ({
  code: String(code),
  name: String(name),
  strategy: String(strategy),
  direction: 'up',
  stage: String(stage),
  stage_label: String(stage_label),
  price: Number(price),
  change_pct: Number(change_pct),
  volume_ratio: Number(volume_ratio),
  turnover: Number(turnover),
  date: demoDate,
  net_inflow: null,
  inflow: null,
  outflow: null,
  strength: 5,
  signal: String(stage_label),
  reasons: ['守住关键防守价', '量价结构符合观察条件']
}))

export const demoIntraday: IntradayWzqStatus = {
  date: demoDate,
  prev_date: '2026-12-10',
  enabled: true,
  prepared: true,
  last_scan: `${demoDate}T10:36:28`,
  interval_seconds: 45,
  items: [
    {
      code: '002532',
      name: '天山铝业',
      background: '昨日炸板',
      stage: 'confirmed',
      stage_label: '突破确认',
      actionable: true,
      price: 12.68,
      trigger_price: 12.6,
      max_buy: 12.75,
      defense: 12.28,
      stop: 12.05,
      quote_time: `${demoDate} 10:36:28`,
      note: '收复均价与前高，经过新行情确认；规则待验证'
    }
  ]
}

export const demoSell: SellSignal[] = [
  {
    code: '300750',
    name: '宁德时代',
    strategy: '20日线破位',
    level: '预警',
    price: 218.8,
    change_pct: -2.16,
    volume_ratio: 1.76,
    date: demoDate,
    time: '10:35:06',
    reasons: ['现价跌破 MA20 防守线', '盘中预警，等待尾盘确认']
  }
]

export const demoHoldings: HoldingQuote[] = [demoSell[0], demoSignals[1]].map(
  ({ code, name, price, change_pct }) => ({
    code,
    name,
    price,
    change_pct,
    quote_time: '20261211103628',
    quote_status: 'live'
  })
)

export const demoSentiment: SentimentPanel = {
  date: demoDate,
  state: '发酵期',
  coef: 1,
  reasons: ['点火溢价回升，量能温和放大'],
  factors: {
    premium: 3.36,
    n_zt: 67,
    max_streak: 5,
    bomb_rate: 22.4,
    ld: 3,
    ad: 2.18,
    vol_chg: 8.6
  }
}

export const demoKline: ScreenKline[] = Array.from({ length: 48 }, (_, i) => ({
  date: `示例 ${i + 1}`,
  close: Number(
    (10.2 + i * 0.043 + Math.sin(i * 0.72) * 0.35 + (i > 39 ? (i - 39) * 0.09 : 0)).toFixed(2)
  ),
  ma20: Number((10.1 + i * 0.04).toFixed(2))
}))
