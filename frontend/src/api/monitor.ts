/**
 * 主升浪捕手 API 封装
 * 统一走模板的 request（含 /api 前缀代理，自动解包 data）
 */
import request from '@/utils/http'

export interface IntradayWzqItem {
  code: string
  name: string
  background: string
  stage: string
  stage_label: string
  actionable: boolean
  price?: number
  vwap?: number
  key_price?: number
  defense?: number
  trigger_price?: number
  max_buy?: number
  stop?: number
  quote_time?: string
  note: string
  delivery_error?: string
}

export interface IntradayWzqStatus {
  rules?: { quote_max_age: number }
  date: string
  prev_date?: string
  enabled: boolean
  prepared: boolean
  last_scan?: string
  gate?: string
  error?: string
  interval_seconds: number
  items: IntradayWzqItem[]
  scan_result?: { success: boolean; reason?: string }
}

export interface WaveSignal {
  code: string
  name: string
  strategy: string
  direction: 'up' | 'down'
  stage?: string
  stage_label?: string
  date: string
  price: number
  change_pct: number
  reasons: string[]
  signal: string
  strength: number
  type: string
}

export interface MarketStatus {
  scan_date?: string
  previous_date?: string
  close_date?: string
  status: string
  label: string
  date: string
  time: string
  timezone: string
}

/** 全市场扫描信号 */
export interface MarketSignal {
  defense?: number
  limit_price?: number
  sealed?: boolean
  quote_time?: string
  code: string
  name: string
  strategy: string
  direction: 'up' | 'down'
  stage: string
  stage_label: string
  date: string
  price: number
  change_pct: number
  volume_ratio: number | null
  turnover: number | null
  net_inflow: number | null
  inflow: number | null
  outflow: number | null
  reasons: string[]
  signal: string
  strength: number
}

/** 站内通知 */
/** 昨日涨停跟进 */
export interface YesterdayRow {
  code: string
  name: string
  industry: string
  market_board: string
  prev_streak: number
  category: string
  note: string
  price: number | null
  change_pct: number | null
  open_pct: number | null
  high_pct: number | null
  low_pct: number | null
  volume_ratio: number | null
  turnover: number | null
  amount: number | null
}

/** 持仓卖出信号 */
export interface SellSignal {
  history_label?: string
  exit_alert?: boolean
  price_stage?: 1 | 2 | 3
  quote_time?: string
  code: string
  name: string
  strategy: string
  level: '观察' | '预警' | '确认'
  price: number
  change_pct: number
  volume_ratio: number | null
  reasons: string[]
  date: string
  time: string
}

export interface NoticeItem {
  id: string
  time: string
  title: string
  body: string
  kind: string
  read: boolean
  signals: MarketSignal[]
  email_body?: string
  email_signals?: MarketSignal[]
}

export interface WatchlistSignal {
  strategy: string
  direction: 'up' | 'down'
  strength: number
}

export interface WatchlistRow {
  code: string
  name: string
  price: number | null
  change_pct: number | null
  turnover: number | null
  volume_ratio: number | null
  date: string
  signals: WatchlistSignal[]
  up_count: number
  down_count: number
}

/** 信号验证：单条实盘信号记录 */
/** 异动 / 板块 / 龙虎榜通用记录。
 *
 * 三类接口共用同一表格组件，字段随场景不同，因此除公共字段外全部可选：
 * - 个股异动：code/name/price/change_pct/volume_ratio/turnover/amplitude/speed/reasons/signal
 * - 资金异动：code/name/net_flow/net_pct/direction/signal
 * - 板块：board_name/board_code/board_type/change_pct/turnover/up_count/down_count/leader
 * - 龙虎榜：code/name/net_buy/reason/signal
 */
export interface Signal {
  code?: string
  name?: string
  price?: number | null
  change_pct?: number | null
  volume_ratio?: number | null
  turnover?: number | null
  amplitude?: number | null
  speed?: number | null
  reasons?: string[]
  signal?: string
  score?: number
  direction?: 'in' | 'out' | 'up' | 'down' | string
  net_flow?: number
  net_pct?: number | null
  net_buy?: number
  board_name?: string
  board_code?: string
  board_type?: string
  up_count?: number
  down_count?: number
  leader?: string
  leader_pct?: number
  abnormal?: boolean
  reason?: string
  raw?: unknown
  date?: string
  [key: string]: unknown
}

export interface SignalOutcomeRecord {
  id: string
  tdate: string
  code: string
  name: string
  strategy: string
  direction: 'up' | 'down'
  stage_label: string
  entry_price: number | null
  change_pct: number | null
  reasons: string[]
  source: string
  recorded_at: string
  pushed_at: string[]
  outcome: {
    status: 'pending' | 'resolved' | 'no_data'
    r_t1?: number
    r_t5?: number
    r_t10?: number
    win_t1?: boolean
    win_t5?: boolean
    win_t10?: boolean
    mfe_t10?: number
    mae_t10?: number
  }
}

/** 信号验证：统计汇总 */
export interface HorizonStat {
  n: number
  win_rate?: number
  avg?: number
  med?: number
  sum_wan?: number
}

export interface SignalOutcomeSummary {
  total: number
  resolved: number
  pending: number
  no_data: number
  horizons: { t1: HorizonStat; t5: HorizonStat; t10: HorizonStat }
  by_direction: { up: Record<string, HorizonStat>; down: Record<string, HorizonStat> }
  by_strategy: Array<{
    strategy: string
    direction: 'up' | 'down'
    total: number
    resolved: number
    t1: HorizonStat
    t5: HorizonStat
    t10: HorizonStat
  }>
}

/** ETF 池内标的（含纸面持仓状态） */
export interface EtfPoolItem {
  code: string
  name: string
  price: number | null
  date: string | null
  in_position: boolean
  entry_date?: string
  entry_price?: number | null
  life_line?: number | null
  pnl_pct?: number | null
  flags?: {
    squeeze?: boolean
    freeze?: boolean
    in_pos?: boolean
    z20?: number
    r5?: number
    vr?: number
  }
}

/** ETF 今日扫描行（含 watch 级：冰点/收缩观察——不进验证闭环） */
export interface EtfScanSignal {
  code: string
  name: string
  strategy: string
  stage: 'trigger' | 'watch'
  stage_label: string
  direction: 'up' | 'down'
  price: number
  change_pct: number
  reasons: string[]
}

export interface EtfScanItem {
  code: string
  name: string
  price: number
  chg: number
  date: string
  flags: { squeeze: boolean; freeze: boolean; in_pos: boolean }
  readings: Record<string, any>
  signals: EtfScanSignal[]
}

/** ETF trigger 信号（含验证结果） */
export interface EtfSignal {
  id: string
  tdate: string
  code: string
  name: string
  strategy: string
  direction: 'up' | 'down'
  entry_price: number | null
  reasons: string[]
  source: string
  outcome: {
    status: 'pending' | 'resolved' | 'no_data'
    r_t1?: number
    r_t5?: number
    r_t10?: number
  }
}

/** 全市场 ETF 搜索/热榜行 */
export interface EtfSearchItem {
  code: string
  name: string
  price: number | null
  pct: number | null
  volume: number | null
  turnover?: number | null
}

/** ETF 资金画像（盘中 60 秒级）：主力净流入/主动买占比/折溢价合成 0~100 资金分 */
export interface EtfFundItem {
  code: string
  name: string
  price: number
  pct: number
  vr?: number | null
  /** 主力净流入(亿)：新浪四档大单口径优先，不可用时降级东财 f62 / 腾讯代理 */
  net_in_yi?: number | null
  /** 主力净占比(%) = 主力净额/成交额 */
  net_ratio?: number | null
  /** 超大单净额(亿)：仅新浪四档口径有值 */
  super_net_yi?: number | null
  /** 大单净额(亿)：仅新浪四档口径有值 */
  big_net_yi?: number | null
  /** 散户净额(亿) = 中单+小单 */
  retail_net_yi?: number | null
  /** 新浪四档口径的成交额(亿) */
  flow_amt_yi?: number | null
  /** 主动买占比 = 外盘/(外盘+内盘) */
  abr?: number | null
  /** 折溢价率(%) = 场内价/IOPV − 1 */
  premium?: number | null
  /** 现价距当日成交均价(%) */
  gap_to_avg?: number | null
  amount_yi?: number
  score: number
  grade: string
  grade_label: string
  tags: string[]
  action: 'buy_watch' | 'sell_watch' | 'hold'
  source?: string
  in_position?: boolean
}

/**
 * 个股主力资金画像（东财数据中心真实大单口径）。
 *
 * quadrant 由「主力 20 日成本位置 × 当日资金方向」合成：
 *   获利派发（浮盈且流出）／加仓推升（浮盈且流入）／护盘吸筹（被套且流入）／割肉出逃（被套且流出）。
 * 这是观察维度，不是买卖点——东财只给当日快照，无法回测。
 */
export interface StockFlowItem {
  code: string
  name: string
  close?: number | null
  pct?: number | null
  amount_yi?: number | null
  /** 主力净流入(亿)：超大单净 + 大单净 */
  prime_net_yi: number
  /** 主力净占比(%) = 主力净额/成交额 */
  prime_ratio?: number | null
  super_net_yi?: number
  big_net_yi?: number
  /** 主力 20 日成本价 */
  cost20?: number | null
  cost60?: number | null
  /** 现价相对主力 20 日成本(%)：正=主力浮盈，负=主力被套 */
  cost20_gap?: number | null
  cost60_gap?: number | null
  /** 机构参与度(%) */
  org_part?: number | null
  score?: number | null
  rank?: number | null
  /** 东财报表的数据日期（YYYY-MM-DD） */
  date?: string | null
  /** 数据非当日（盘前东财报表明细未更新），此时结论只能当昨日参考 */
  stale?: boolean
  quadrant: string
  action: 'buy_watch' | 'sell_watch' | 'hold'
  tags: string[]
  source?: string
}

/** ETF 竞价资金（9:26 快照，收盘后可回看） */
export interface EtfAuctionItem {
  code: string
  name: string
  price: number
  gap: number
  auc_vol_wan: number
  share_ratio: number | null
  premium?: number | null
  layer: string
  note: string
  advice: 'buy' | 'sell' | 'watch' | 'hold' | 'avoid'
  in_position: boolean
}

/** 情绪周期面板 */
export interface SentimentPanel {
  error?: string
  date: string
  state: string
  coef: number
  reasons: string[]
  factors: {
    premium?: number
    n_zt?: number
    accel?: number
    max_streak?: number
    bomb_rate?: number | null
    ld?: number
    ad?: number
    first_ratio?: number
    prom_rate?: number
    vol_chg?: number | null
    mom5?: number | null
  }
  time?: string
}

export interface EtfStatus {
  enabled: boolean
  pool: EtfPoolItem[]
  last_scan: any
  cache_n: number
}

export const monitorApi = {
  health: () => request.get({ url: '/api/health' }),
  marketStatus: () => request.get<MarketStatus>({ url: '/api/market/status' }),

  /** 主升浪总览 */
  mainwaveOverview: () => request.get<any>({ url: '/api/mainwave/overview' }),

  /** 扫描标的池主升浪信号（refresh=true 强制刷新K线缓存） */
  mainwaveScan: (refresh = false) =>
    request.get<{ signals: WaveSignal[]; scanned: number; time: string }>({
      url: '/api/mainwave/scan',
      params: { refresh }
    }),

  /** 单只股票战法详情 */
  mainwaveStock: (code: string) =>
    request.get<{ code: string; signals: WaveSignal[] }>({ url: `/api/mainwave/stock/${code}` }),

  /** 个股日K线 + MA5/10/20 */
  stockKline: (code: string, days = 120) =>
    request.get<{ code: string; name: string; rows: any[] }>({
      url: `/api/stock/kline/${code}`,
      params: { days }
    }),

  /** 个股日内分钟K线 */
  stockIntraday: (code: string, period = '5') =>
    request.get<{ code: string; period: string; date: string | null; source: string; rows: any[] }>({
      url: `/api/stock/intraday/${code}`,
      params: { period }
    }),

  /** 战法清单与开关 */
  strategies: () => request.get<any[]>({ url: '/api/mainwave/strategies' }),

  /** 标的池（自选股式管理） */
  watchlist: () => request.get<{ rows: WatchlistRow[]; total: number; updated_at: string }>({
    url: '/api/watchlist'
  }),
  watchlistSearch: (q: string, limit = 12) =>
    request.get<Array<{ code: string; name: string }>>({
      url: '/api/watchlist/search',
      params: { q, limit }
    }),
  watchlistAdd: (code: string) =>
    request.post<any>({ url: '/api/watchlist', data: { code } }),
  watchlistCodes: () => request.get<{ codes: string[] }>({ url: '/api/watchlist/codes' }),
  watchlistAddBatch: (codes: string[]) =>
    request.post<{ codes: string[]; added: string[]; skipped: string[]; invalid: string[] }>({
      url: '/api/watchlist/batch',
      data: { codes }
    }),
  watchlistRemove: (code: string) =>
    request.del<any>({ url: `/api/watchlist/${code}` }),
  watchlistReorder: (codes: string[]) =>
    request.put<any>({ url: '/api/watchlist/order', data: { codes } }),

  /** 配置 */
  getConfig: () => request.get<any>({ url: '/api/config' }),
  putConfig: (data: any) => request.put<any>({ url: '/api/config', data }),
  resetConfig: () => request.post<any>({ url: '/api/config/reset' }),

  /** 邮件测试 */
  notifyTest: (channelId?: string) =>
    request.post<any>({ url: '/api/notify/test', data: { channel_id: channelId } }),
  /** 邮件通道分步自检（配置 → DNS → 端口 → 授权 → 实发） */
  notifyVerify: (channelId?: string) =>
    request.post<any>({ url: '/api/notify/verify', data: { channel_id: channelId } }),
  /** 最近邮件发送记录（含失败原因） */
  notifyLog: (limit = 50) =>
    request.get<any>({ url: '/api/notify/log', params: { limit } }),

  /** 手动扫描并推送邮件 */
  scan: () => request.post<any>({ url: '/api/monitor/scan' }),

  /** 自动盯盘开关 */
  status: () => request.get<any>({ url: '/api/monitor/status' }),
  start: () => request.post<any>({ url: '/api/monitor/start' }),
  stop: () => request.post<any>({ url: '/api/monitor/stop' }),

  /** 告警历史 */
  history: (limit = 50) => request.get<any[]>({ url: '/api/monitor/history', params: { limit } }),
  clearHistory: () => request.del<any>({ url: '/api/monitor/history' }),

  /** 个股异动（涨跌幅 / 量比 / 换手 / 涨速 / 振幅） */
  stockAnomalies: () =>
    request.get<Signal[]>({ url: '/api/monitor/stock-anomalies', timeout: 60000 }),
  /** 资金异动（口径见后端：四档大单优先，降级时 signal 文案会标注） */
  fundAnomalies: () =>
    request.get<Signal[]>({ url: '/api/monitor/fund-anomalies', timeout: 60000 }),
  /** 盘中快速变化（涨幅 / 量比突变） */
  stockChanges: (limit = 50) =>
    request.get<Signal[]>({ url: '/api/monitor/stock-changes', params: { limit } }),
  /** 涨停板（date 缺省取最近交易日） */
  limitUp: (date?: string) =>
    request.get<Signal[]>({
      url: '/api/monitor/limit-up',
      params: date ? { date } : {},
      timeout: 60000
    }),

  /** 板块异动（超阈值）与板块全景（board_type：行业 / 概念） */
  sectorAnomalies: () =>
    request.get<Signal[]>({ url: '/api/monitor/sector-anomalies', timeout: 60000 }),
  sectors: (boardType = '行业') =>
    request.get<Signal[]>({ url: '/api/monitor/sectors', params: { board_type: boardType } }),

  /** 龙虎榜（start/end 为 YYYY-MM-DD，缺省取最近交易日） */
  dragonTiger: (start?: string, end?: string) =>
    request.get<Signal[]>({
      url: '/api/monitor/dragon-tiger',
      params: {
        ...(start ? { start_date: start } : {}),
        ...(end ? { end_date: end } : {})
      },
      timeout: 60000
    }),

  /** 全市场扫描与双时点推送 */
  marketScan: (push = false) =>
    request.post<any>({ url: `/api/market/scan?push=${push}` }),
  marketSignals: () =>
    request.get<{ snapshot: any; signals: MarketSignal[]; last?: { saved_at?: string; source?: string } | null }>({ url: '/api/market/signals' }),
  marketScanStatus: () => request.get<any>({ url: '/api/market/scan-status' }),
  intradayWzq: () => request.get<IntradayWzqStatus>({ url: '/api/wzq/intraday' }),
  intradayWzqScan: () => request.post<IntradayWzqStatus>({ url: '/api/wzq/intraday/scan' }),
  marketReplay: (date: string) =>
    request.get<any>({ url: `/api/market/replay?date=${date}`, timeout: 120000 }),
  marketReplayDates: () =>
    request.get<any>({ url: '/api/market/replay/dates', timeout: 120000 }),
  marketReplayRefresh: () =>
    request.post<any>({ url: '/api/market/replay/refresh' }),
  marketPushNow: () => request.post<any>({ url: '/api/market/push-now' }),

  /** 昨日涨停跟进 */
  yesterdaySnapshot: () => request.get<{
    snapshot: any; rows: YesterdayRow[]; times: string[]; last?: { saved_at?: string; source?: string } | null
  }>({ url: '/api/yesterday/snapshot' }),
  yesterdayScan: () => request.post<any>({ url: '/api/yesterday/scan' }),
  tdxLatest: () => request.get<{ date: string; window?: number; signals: Record<string, { signal: string; days_ago: number }[]>; computing?: boolean; hint?: string }>({ url: '/api/tdx/latest' }),
  positionsPlan: () => request.get<{ plans: any[]; time: string }>({ url: '/api/positions/plan', timeout: 60000 }),
  lanbanCandidates: () => request.get<{ date: string; n: number; candidates: any[] }>({ url: '/api/lanban/candidates' }),
  yesterdayPush: () => request.post<any>({ url: '/api/yesterday/push-now' }),

  /** 持有标记 */
  holdings: () => request.get<{ rows: any[]; codes: string[]; costs: Record<string, number> }>({ url: '/api/holdings' }),
  holdingsAdd: (code: string, cost?: number) => request.post<any>({ url: '/api/holdings', data: { code, cost } }),
  holdingsCost: (code: string, cost: number | null) => request.put<any>({ url: `/api/holdings/${code}/cost`, data: { cost } }),
  holdingsRemove: (code: string) => request.del<any>({ url: `/api/holdings/${code}` }),

  /** 持仓卖出风控 */
  sellStatus: () => request.get<any>({ url: '/api/sell/status' }),
  sellSignals: () => request.get<{ signals: SellSignal[] }>({ url: '/api/sell/signals' }),
  sellScan: (confirm = false) => request.post<any>({ url: `/api/sell/scan?confirm=${confirm}` }),
  sellPush: (confirm = false) => request.post<any>({ url: `/api/sell/push-now?confirm=${confirm}` }),

  /** 站内通知 */
  notices: (limit = 100) =>
    request.get<{ items: NoticeItem[]; unread: number; total: number }>({
      url: '/api/notifications', params: { limit }
    }),
  noticeUnread: () => request.get<{ count: number }>({ url: '/api/notifications/unread' }),
  noticeRead: (id?: string) =>
    request.post<any>({ url: `/api/notifications/read${id ? `?notify_id=${id}` : ''}` }),
  noticeClear: () => request.del<any>({ url: '/api/notifications' }),

  /** 信号验证闭环（实盘信号 T+1/5/10 结果回填） */
  signalOutcomesSummary: () => request.get<SignalOutcomeSummary>({ url: '/api/signaloutcomes/summary' }),
  signalOutcomesSignals: (status = 'all', limit = 100, strategy?: string) =>
    request.get<{ items: SignalOutcomeRecord[] }>({
      url: '/api/signaloutcomes/signals',
      params: { status, limit, strategy }
    }),
  signalOutcomesRun: () => request.post<SignalOutcomeSummary & { last_run: any }>({ url: '/api/signaloutcomes/run' }),

  /** 情绪周期面板（六态标签+仓位系数，15:18 收盘推送） */
  sentimentPanel: () => request.get<SentimentPanel>({ url: '/api/sentiment/panel' }),

  /** ETF 监控（S4 波动收缩突破，T+1 收盘确认口径） */
  etfStatus: () => request.get<EtfStatus>({ url: '/api/etf/status' }),
  etfSignals: (limit = 50) => request.get<{ items: EtfSignal[] }>({ url: '/api/etf/signals', params: { limit } }),
  etfSearch: (q: string, limit = 30) => request.get<{ items: EtfSearchItem[] }>({ url: '/api/etf/search', params: { q, limit } }),
  etfHotlist: (limit = 15) => request.get<{ pct: EtfSearchItem[]; volume: EtfSearchItem[]; n: number }>({ url: '/api/etf/hotlist', params: { limit } }),
  etfPoolAdd: (code: string, name = '') => request.post<any>({ url: '/api/etf/pool', data: { code, name } }),
  etfPoolRemove: (code: string) => request.del<any>({ url: `/api/etf/pool/${code}` }),
  etfHoldingsToggle: (code: string, cost?: number | null) =>
    request.post<any>({ url: `/api/etf/holdings/${code}`, params: cost ? { cost } : {} }),
  /** 单独修改持仓 ETF 成本价（不动持仓标记）；cost<=0 清除 */
  etfHoldingsCost: (code: string, cost: number) =>
    request.put<any>({ url: `/api/etf/holdings/${code}/cost`, data: { cost } }),
  etfScan: () => request.post<any>({ url: '/api/etf/scan' }),
  etfRefresh: () => request.post<any>({ url: '/api/etf/refresh' }),
  /** 资金监控：scope=pool 池内画像／global 全市场资金榜 */
  etfFund: (scope: 'pool' | 'global' = 'pool', top = 20) =>
    request.get<{
      scope: string
      n: number
      items: EtfFundItem[]
      time: string
      /** 整批数据口径：sina=新浪四档大单 / eastmoney=东财 / tencent_proxy=腾讯代理（降级）/ mixed */
      source?: 'sina' | 'eastmoney' | 'tencent_proxy' | 'mixed' | 'none'
      /** 是否发生口径降级（代理口径不区分单笔大小、封板时会反号） */
      degraded?: boolean
      /** 真实大单口径占比 0~1 */
      real_ratio?: number
    }>({
      url: '/api/etf/fund',
      params: { scope, top }
    }),
  /** 竞价资金快照（9:15–9:35 之外返回最近一次快照，window_ok=false） */
  etfAuction: () =>
    request.get<{ window_ok: boolean; items: EtfAuctionItem[]; note?: string; time?: string }>({
      url: '/api/etf/auction'
    }),
  /** 收盘前预确认（14:45 自动推送；此处只预览不重复发邮件）
   *  后端返回的 buy/sell/near 是元组数组：[code, name, price, 线位...] */
  etfPreconfirm: () =>
    request.get<{
      success: boolean
      date: string
      buy: Array<[string, string, number, number]>
      sell: Array<[string, string, number, number]>
      near: Array<[string, string, number, number, number]>
      error?: string
    }>({ url: '/api/etf/preconfirm' }),
  /** 个股主力资金（东财真实大单口径 + 主力 20/60 日成本线） */
  stockFlow: (scope: 'pool' | 'holdings' | 'global' | 'codes' = 'pool', opts: { top?: number; codes?: string[] } = {}) =>
    request.get<{ scope: string; n: number; items: StockFlowItem[]; time: string }>({
      url: '/api/stock/flow',
      params: { scope, top: opts.top ?? 30, codes: (opts.codes || []).join(',') }
    })
}
