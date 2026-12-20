<script setup lang="ts">
  import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
  import { useRouter } from 'vue-router'
  import {
    Aim,
    BottomRight,
    CircleCheck,
    Collection,
    Compass,
    FullScreen,
    Lightning,
    Message,
    Operation,
    Refresh,
    Right,
    ScaleToOriginal,
    Search,
    SwitchButton,
    TopRight,
    TrendCharts,
    Umbrella,
    VideoPause,
    VideoPlay,
    View,
    Warning
  } from '@element-plus/icons-vue'
  import { ElMessage } from 'element-plus'
  import {
    screenApi,
    type MonitorStatus,
    type HoldingQuote,
    type IgnitionStatus,
    type ScanSnapshot,
    type ScreenFilter,
    type ScreenPicks,
    type ScreenKline,
    type SellStatus,
    type TdxSnapshot
  } from '@/api/screen'
  import { fetchAppVersion } from '@/api/app'
  import NoticeInbox from '@/components/business/NoticeInbox.vue'
  import type {
    IntradayWzqStatus,
    MarketSignal,
    MarketStatus,
    NoticeItem,
    SellSignal,
    SentimentPanel
  } from '@/api/monitor'
  import {
    demoDate,
    demoHoldings,
    demoIntraday,
    demoKline,
    demoSell,
    demoSentiment,
    demoSignals,
    demoSnapshot
  } from './demo'
  import {
    activeBuyItems,
    type Candidate,
    observationItems,
    liveEntries,
    scanDue,
    breadthLabel,
    holdingRows,
    normalizeDate,
    chartAtScan,
    quoteTime,
    refreshDelay,
    riskItems,
    riskScanComplete,
    scanItems
  } from './signals'

  defineOptions({ name: 'MonitorScreen' })
  const router = useRouter()
  const root = ref<HTMLElement>()
  const demo = ref(false)
  const motion = ref(true)
  const autoRefresh = ref(true)
  const loading = ref(false)
  const scanning = ref(false)
  const scanInterval = ref(0)
  const marketFilter = ref<ScreenFilter>()
  let scanStarted = 0
  const intervalLabel = computed(() =>
    scanInterval.value % 60 ? scanInterval.value + ' 秒' : scanInterval.value / 60 + ' 分钟'
  )
  const filterLabel = computed(() => {
    const f = marketFilter.value
    if (!f) return ''
    const boards = [f.main_board && '主板', f.cyb && '创业板', f.kcb && '科创板', f.bj && '北交所']
    return [
      boards.filter(Boolean).join('/') || '未选板块',
      !f.include_st && '排除 ST',
      f.min_price && '最低 ' + f.min_price + ' 元',
      f.max_price && '最高 ' + f.max_price + ' 元',
      f.turnover_max && '换手≤' + f.turnover_max + '%',
      f.vp_combo_filter_enabled && '量价过滤'
    ]
      .filter(Boolean)
      .join(' · ')
  })
  const fullscreen = ref(false)
  const now = ref(Date.now())
  const lastSync = ref(0)
  const marketSyncedAt = ref(0)
  const failures = ref<string[]>([])
  const market = ref<MarketStatus | null>(null)
  const snapshot = ref<ScanSnapshot | null>(null)
  const signals = ref<MarketSignal[]>([])
  const picks = ref<ScreenPicks | null>(null)
  const monitor = ref<MonitorStatus | null>(null)
  const sellStatus = ref<SellStatus | null>(null)
  const sellSignals = ref<SellSignal[]>([])
  const holdings = ref<HoldingQuote[]>([])
  const ignition = ref<IgnitionStatus | null>(null)
  const intraday = ref<IntradayWzqStatus | null>(null)
  const sentiment = ref<SentimentPanel | null>(null)
  const tdx = ref<TdxSnapshot | null>(null)
  const strategies = ref<string[]>([])
  const mode = ref('')
  const notices = ref<NoticeItem[]>([])
  const inboxVisible = ref(false)
  const selectedNotice = ref<NoticeItem>()
  function openInbox(notice?: NoticeItem) {
    selectedNotice.value = notice
    inboxVisible.value = true
  }
  const selectedKey = ref('')
  const selectedFilter = ref('all')
  const search = ref('')
  const kline = ref<ScreenKline[]>([])
  const chartLoading = ref(false)
  const chartError = ref(false)
  const eventLog = ref<{ id: number; time: string; message: string; tone: string }[]>([])
  const versionLabel = ref('—')
  let timer: ReturnType<typeof setInterval> | undefined
  let disposed = false
  let chartRequest = 0
  let nextRefresh = 0
  let nextProgress = 0
  let refreshAfterScan = false

  const dateTime = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })
  const clock = computed(() => dateTime.format(now.value))
  const scanDate = computed(() => normalizeDate(market.value?.scan_date))
  const closeDate = computed(() => normalizeDate(market.value?.close_date))
  const scanData = computed(() => {
    if (demo.value) return demoSnapshot
    return scanDate.value && normalizeDate(snapshot.value?.scan_date) === scanDate.value
      ? snapshot.value
      : null
  })
  const scanRunning = computed(() => !demo.value && (scanning.value || snapshot.value?.running))
  const modeChanged = computed(
    () => !demo.value && scanData.value?.run_mode && scanData.value.run_mode !== mode.value
  )
  const complete = computed(
    () =>
      demo.value ||
      (!scanRunning.value && !modeChanged.value && scanData.value?.outcome === 'complete')
  )
  const marketSignals = computed(() =>
    demo.value
      ? demoSignals
      : !complete.value
        ? []
        : scanItems(signals.value, scanData.value, scanDate.value, strategies.value)
  )
  const enabledNames = computed(() =>
    demo.value
      ? '洗盘反包 · 涨停回调'
      : strategies.value.join(' · ') || (scanData.value ? '未启用全市场战法' : '等待战法配置')
  )
  const scanNote = computed(() => {
    if (demo.value) return '演示雷达运行中'
    if (scanRunning.value) return '正在扫描候选标的'
    if (modeChanged.value) return '运行模式已变更，请重新扫描'
    if (!scanData.value) return '等待有效扫描数据'
    if (complete.value && !signals.value.length)
      return ['主策略零命中', scanData.value.note].filter(Boolean).join(' · ')
    if (scanData.value.note) return scanData.value.note.replace('立即扫描', '启动全市场扫描')
    if (!complete.value) return '该交易日尚未扫描'
    if (signals.value.length !== marketSignals.value.length)
      return '已隐藏日期或战法不符的信号，请重新扫描'
    return marketSignals.value.length ? '已完成扫描' : '扫描完成，零命中'
  })
  const warnings = computed(() => scanData.value?.warnings?.join('、'))
  const breadth = computed(() =>
    breadthLabel(
      scanRunning.value || modeChanged.value ? null : scanData.value,
      demo.value ? null : ignition.value,
      market.value?.date || ''
    )
  )
  const holdingData = computed(() =>
    demo.value
      ? demoHoldings
      : holdingRows(holdings.value, market.value, Math.max(0, now.value - marketSyncedAt.value))
  )
  const intraData = computed(() =>
    demo.value
      ? demoIntraday
      : market.value && normalizeDate(intraday.value?.date) === market.value.date
        ? intraday.value
        : null
  )
  const sellData = computed(() =>
    demo.value ? demoSell : riskItems(sellSignals.value, sellStatus.value, market.value?.date || '')
  )
  const historical = computed(
    () => !demo.value && !!scanDate.value && scanDate.value !== market.value?.date &&
      (market.value?.status === 'pre_open' || market.value?.status === 'closed')
  )
  const displaySellData = computed(() =>
    historical.value ? riskItems(sellSignals.value, sellStatus.value, scanDate.value) : sellData.value
  )
  const exitCodes = computed(
    () => new Set(sellData.value.filter((s) => s.exit_alert).map((s) => s.code))
  )
  const riskReady = computed(
    () =>
      demo.value ||
      (!failures.value.includes('卖出信号') &&
        riskScanComplete(sellStatus.value, market.value?.date || ''))
  )
  const riskLabel = computed(() => {
    const status = sellStatus.value
    if (demo.value) return '示例'
    if (!status || failures.value.includes('卖出信号')) return '未连接'
    if (!status.enabled) return '未启用'
    if (!status.holdings.length) return '暂无持仓'
    if (riskReady.value) return '观察 / 预警 / 确认'
    if (sellData.value.length && !status.scan_date) return '当日记录 · 扫描覆盖未知'
    return normalizeDate(status.scan_date) === market.value?.date
      ? `数据不全 ${status.checked_count ?? 0}/${status.holdings.length}`
      : '等待当日扫描'
  })
  const mood = computed(() =>
    demo.value
      ? demoSentiment
      : closeDate.value &&
          sentiment.value?.factors &&
          normalizeDate(sentiment.value.date) === closeDate.value
        ? sentiment.value
        : null
  )
  const tdxReady = computed(
    () =>
      closeDate.value && !tdx.value?.computing && normalizeDate(tdx.value?.date) === closeDate.value
  )
  const dataDate = computed(() => normalizeDate(scanData.value?.scan_date) || '等待扫描')
  const trading = computed(
    () => !demo.value && market.value?.status === 'trading' && !failures.value.includes('市场状态')
  )
  const buyItems = computed(() =>
    demo.value
      ? demoIntraday.items
      : failures.value.includes('盘中确认') ||
          failures.value.includes('市场状态') ||
          now.value - marketSyncedAt.value > 60000
        ? []
        : activeBuyItems(
            intraday.value,
            market.value,
            Math.max(0, now.value - marketSyncedAt.value)
          )
  )
  const entries = computed(() => {
    if (
      demo.value ||
      warnings.value ||
      (ignition.value?.state?.collapsed &&
        normalizeDate(ignition.value.state.date) === market.value?.date)
    )
      return []
    const excluded = new Set(
      [...holdingData.value, ...sellData.value, ...buyItems.value].map((s) => s.code)
    )
    return liveEntries(
      marketSignals.value,
      market.value,
      Math.max(0, now.value - marketSyncedAt.value)
    ).filter((s) => !excluded.has(s.code))
  })
  const syncLabel = computed(() =>
    demo.value
      ? 'DEMO / 示例数据'
      : loading.value
        ? '正在同步数据'
        : failures.value.length
          ? `${failures.value.length} 项连接异常`
          : lastSync.value
            ? '数据通道已连接'
            : '等待数据连接'
  )
  // 优选只供观察，主策略计数、雷达和实时买点只读取 marketSignals。
  const observations = computed(() => {
    if (demo.value) return []
    const blocked = new Set([...holdingData.value, ...sellData.value].map((s) => s.code))
    return observationItems(picks.value, scanDate.value).filter((s) => !blocked.has(s.code))
  })
  const candidateGroups = computed(() => {
    const match = (s: Candidate) =>
      (selectedFilter.value === 'all' || s.stage === selectedFilter.value) &&
      (s.name + s.code + s.strategy).includes(search.value.trim())
    const strat = observations.value.filter((s) => s.stage_label === '策略命中')
    const dip = observations.value.filter((s) => s.stage_label === '水下爆量低吸')
    const tech = observations.value.filter((s) => s.stage_label === '技术补位·仅观察')
    return [
      { label: '主策略', rows: marketSignals.value.filter(match) },
      { label: (picks.value?.label || '同日优选') + ' · 策略命中（可小仓试错）', rows: strat.filter(match) },
      { label: (picks.value?.label || '同日优选') + ' · 水下爆量低吸（正期望·当日执行）', rows: dip.filter(match) },
      { label: (picks.value?.label || '同日优选') + ' · 技术补位（负期望·仅观察）', rows: tech.filter(match) }
    ].filter((group) => group.rows.length)
  })
  const filteredSignals = computed(() => candidateGroups.value.flatMap<Candidate>((group) => group.rows))
  const signalKey = (s: Candidate) => `${s.code}-${s.strategy}`
  const selected = computed(
    () =>
      filteredSignals.value.find((s) => signalKey(s) === selectedKey.value) ||
      filteredSignals.value[0]
  )
  const chartRows = computed(() => {
    if (!selected.value) return []
    return demo.value
      ? demoKline
      : chartAtScan(kline.value, selected.value, market.value?.previous_date)
  })
  const chartValues = computed(() =>
    chartRows.value
      .flatMap((r) => [r.close, r.ma20])
      .filter((v): v is number => v != null && Number.isFinite(v))
  )
  const chartBounds = computed(() => {
    const values = chartValues.value
    const min = values.length ? Math.min(...values) : 0
    const max = values.length ? Math.max(...values) : 1
    const pad = Math.max((max - min) * 0.15, 0.05)
    return { min: min - pad, max: max + pad }
  })
  function chartPath(field: 'close' | 'ma20') {
    let start = true
    return chartRows.value
      .map((row, i) => {
        const value = row[field]
        if (value == null || !Number.isFinite(value)) {
          start = true
          return ''
        }
        const x = 10 + (i / Math.max(chartRows.value.length - 1, 1)) * 580
        const y =
          130 -
          ((value - chartBounds.value.min) / (chartBounds.value.max - chartBounds.value.min)) * 115
        const command = start ? 'M' : 'L'
        start = false
        return `${command}${x.toFixed(1)},${y.toFixed(1)}`
      })
      .join(' ')
  }
  const progress = computed(() =>
    scanData.value?.candidates
      ? Math.min(100, (scanData.value.scanned / scanData.value.candidates) * 100)
      : 0
  )
  const engines = computed(() => {
    return [
      {
        name: '主升浪战法',
        sub: enabledNames.value,
        unit: '信号条数',
        icon: TrendCharts,
        tone: 'cyan',
        count: complete.value ? marketSignals.value.length : null,
        state: demo.value
          ? '示例'
          : !scanData.value
            ? '未连接'
            : mode.value === 'monster'
              ? '抓妖股模式'
              : '稳健模式',
        path: 'opportunity'
      },
      {
        name: '通达信指标',
        sub: `近 ${tdx.value?.window || 5} 日 · 去重标的`,
        unit: '标的数',
        icon: Compass,
        tone: 'violet',
        count: demo.value
          ? 12
          : tdxReady.value
            ? Object.keys(tdx.value?.signals || {}).length
            : null,
        state: demo.value
          ? '快照就绪'
          : tdx.value?.computing
            ? '计算中'
            : tdxReady.value
              ? `截至 ${closeDate.value}`
              : tdx.value?.date
                ? '日线截至 ' + normalizeDate(tdx.value.date)
                : '等待数据',
        path: 'strategies'
      },
      {
        name: '盘中弱转强',
        sub: '观察池 · 含未确认',
        unit: '入池标的',
        icon: Lightning,
        tone: 'amber',
        count:
          intraData.value?.enabled && intraData.value.prepared && !intraData.value.error
            ? intraData.value.items.length
            : null,
        state: !intraData.value
          ? '等待数据'
          : !intraData.value.enabled
            ? '未启用'
            : intraData.value.error || intraData.value.gate
              ? '暂停确认'
              : '已启用 · 待验证',
        path: 'opportunity'
      },
      {
        name: '持仓风控',
        sub: '日内下跌 / 冲高回落 / 破位 / 涨停风险',
        unit: '当日提醒',
        icon: CircleCheck,
        tone: 'green',
        count: riskReady.value || sellData.value.length ? sellData.value.length : null,
        state: riskLabel.value,
        path: 'sell'
      }
    ]
  })
  const radarDots = computed(() =>
    marketSignals.value.slice(0, 8).map((s, i) => ({
      key: signalKey(s),
      code: s.code,
      name: s.name,
      x: 50 + Math.cos(i * 2.4) * (18 + (i % 3) * 9),
      y: 50 + Math.sin(i * 2.4) * (18 + (i % 3) * 9)
    }))
  )
  const fmt = (value?: number | null, digits = 2) =>
    value == null || !Number.isFinite(value) ? '—' : value.toFixed(digits)
  const fmtDefense = (value?: number | null) =>
    fmt(value, value != null && value !== Number(value.toFixed(2)) ? 3 : 2)
  const pct = (value?: number | null) =>
    value == null ? '—' : `${value > 0 ? '+' : ''}${fmt(value)}%`
  const timeOnly = (value?: string | null) =>
    value?.match(/[0-9]{2}:[0-9]{2}(?::[0-9]{2})?/)?.[0] || '—'
  const quoteLabels = { live: '实时', lunch: '午休', close: '收盘', stale: '行情暂不可用' }
  const go = (page: string) => router.push(`/monitor/${page}`)

  function log(message: string, tone = 'cyan') {
    if (disposed) return
    eventLog.value = [
      { id: Date.now(), time: dateTime.format(Date.now()).slice(-8), message, tone },
      ...eventLog.value
    ].slice(0, 18)
  }
  async function load() {
    if (loading.value || demo.value || disposed) return
    loading.value = true
    const failed: string[] = []
    let succeeded = 0
    async function source<T>(name: string, fetcher: () => Promise<T>, apply: (data: T) => void) {
      try {
        const data = await fetcher()
        if (disposed) return
        apply(data)
        succeeded++
      } catch {
        failed.push(name)
        if (name === '市场状态') market.value = null
        if (name === '全市场扫描') {
          snapshot.value = null
          signals.value = []
          strategies.value = []
        }
        if (name === '同日优选') picks.value = null
        if (name === '持仓风控') sellStatus.value = null
        if (name === '持仓行情') holdings.value = []
        if (name === '点火确认') ignition.value = null
        if (name === '情绪周期') sentiment.value = null
        if (name === '通达信指标') tdx.value = null
        if (name === '自动盯盘') monitor.value = null
        if (name === '事件通知') notices.value = []
        if (name === '盘中确认') intraday.value = null
        if (name === '卖出信号') sellSignals.value = []
      }
    }
    await Promise.allSettled([
      source('市场状态', screenApi.market, (d) => {
        if (market.value?.status !== d.status || market.value?.date !== d.date) scanStarted = 0
        market.value = d
        marketSyncedAt.value = Date.now()
      }),
      source('全市场扫描', screenApi.scan, (d) => {
        scanInterval.value = d.interval_seconds || 0
        marketFilter.value = d.market_filter
        snapshot.value = d.snapshot
        strategies.value = d.strategies || []
        mode.value = d.run_mode
        signals.value = d.signals || []
      }),
      source('同日优选', screenApi.picks, (d) => {
        picks.value = d
      }),
      source('自动盯盘', screenApi.monitor, (d) => {
        monitor.value = d
      }),
      source('卖出信号', screenApi.sell, (d) => {
        sellSignals.value = d.signals || []
      }),
      source('持仓风控', screenApi.sellStatus, (d) => {
        sellStatus.value = d
      }),
      source('持仓行情', screenApi.holdings, (d) => {
        holdings.value = d.rows || []
      }),
      source('点火确认', screenApi.ignition, (d) => {
        ignition.value = d
      }),
      source('盘中确认', screenApi.intraday, (d) => {
        intraday.value = d
      }),
      source('情绪周期', screenApi.sentiment, (d) => {
        sentiment.value = d?.factors || d?.error ? d : null
      }),
      source('通达信指标', screenApi.tdx, (d) => {
        tdx.value = d
      }),
      source('事件通知', screenApi.notices, (d) => {
        notices.value = d.items || []
      })
    ])
    if (disposed) return
    const previousFailures = failures.value.join(',')
    failures.value = failed.sort()
    if (succeeded) lastSync.value = Date.now()
    if (!eventLog.value.length || failed.join(',') !== previousFailures)
      log(
        failed.length ? `数据通道异常：${failed.join('、')}` : '数据接口已连接',
        failed.length ? 'amber' : 'cyan'
      )
    loading.value = false
    const finished = Date.now()
    const delay = market.value ? refreshDelay(market.value, finished - marketSyncedAt.value) : 30000
    nextRefresh = finished + (tdx.value?.computing ? Math.min(delay, 30000) : delay)
    if (refreshAfterScan) {
      refreshAfterScan = false
      load()
    } else autoScan()
  }
  function autoScan() {
    if (
      disposed ||
      document.hidden ||
      demo.value ||
      !autoRefresh.value ||
      loading.value ||
      scanRunning.value ||
      !scanInterval.value ||
      !strategies.value.length
    )
      return
    const elapsed = Date.now() - marketSyncedAt.value
    if (elapsed > 60000) return
    if (
      scanDue(
        market.value,
        elapsed,
        scanStarted ? Math.max(1, Date.now() - scanStarted) : 0,
        scanInterval.value
      )
    ) {
      runScan(true)
    }
  }
  // 信号接口可能回退到落盘快照，扫描进度单独从内存状态读取。
  let checkingProgress = false
  async function checkProgress() {
    if (checkingProgress || loading.value) return
    checkingProgress = true
    nextProgress = Date.now() + 3000
    try {
      const { scan } = await screenApi.progress(trading.value)
      if (disposed || !scanRunning.value || loading.value) return
      if (scan.running) snapshot.value = scan
      else if (!scanning.value) await load()
    } catch {
      log('扫描进度暂不可用，等待下一次刷新', 'amber')
    } finally {
      checkingProgress = false
    }
  }
  async function runScan(automatic = false) {
    if (scanRunning.value || demo.value || loading.value) return
    scanning.value = true
    scanStarted = Date.now()
    log('已发起全市场扫描，等待引擎返回')
    try {
      const result = await screenApi.runScan(trading.value)
      if (result.paused_by_ignition || result.paused_by_regime) {
        log(result.note || '策略暂停', 'amber')
        if (!automatic) ElMessage.info(result.note || '策略暂停')
      } else if (result.success) {
        log('全市场扫描完成，正在同步候选信号')
        if (!automatic) ElMessage.success('扫描完成')
      } else {
        const reason = result.reason || result.error || '扫描未完成，请查看全市场机会页'
        log(reason, 'amber')
        if (!automatic) ElMessage.warning(reason)
      }
    } catch {
      log('扫描请求未完成，引擎可能仍在运行，请查看扫描状态', 'amber')
      if (!automatic) ElMessage.warning('扫描请求未完成，请查看扫描状态')
    } finally {
      if (Date.now() - scanStarted >= scanInterval.value * 1000) scanStarted = Date.now()
      scanning.value = false
      if (loading.value) refreshAfterScan = true
      else await load()
    }
  }
  async function loadChart() {
    const id = ++chartRequest
    kline.value = []
    chartError.value = false
    chartLoading.value = false
    if (demo.value || !selected.value) return
    chartLoading.value = true
    try {
      const data = await screenApi.kline(selected.value.code)
      if (!disposed && id === chartRequest) kline.value = data.rows || []
    } catch {
      if (!disposed && id === chartRequest) chartError.value = true
    } finally {
      if (!disposed && id === chartRequest) chartLoading.value = false
    }
  }
  watch(
    () =>
      `${demo.value}:${selected.value?.code || ''}:${selected.value?.date || ''}:${scanData.value?.last_scan || ''}`,
    loadChart
  )
  watch(demo, (value) => {
    selectedFilter.value = 'all'
    selectedKey.value = ''
    search.value = ''
    if (!value) resumeScreen()
  })
  function resumeScreen() {
    if (!document.hidden && autoRefresh.value && !demo.value) {
      scanStarted = 0
      load()
    }
  }
  watch(autoRefresh, resumeScreen)
  async function toggleFullscreen() {
    try {
      if (document.fullscreenElement) await document.exitFullscreen()
      else await root.value?.requestFullscreen()
    } catch {
      ElMessage.info('浏览器暂不支持全屏，请使用浏览器全屏快捷键')
    }
  }
  const updateFullscreen = () => {
    fullscreen.value = !!document.fullscreenElement
  }
  onMounted(() => {
    load()
    fetchAppVersion()
      .then(data => {
        if (data?.label) versionLabel.value = data.label
      })
      .catch(() => {
        /* 接口不可用时保持占位 */
      })
    document.addEventListener('fullscreenchange', updateFullscreen)
    document.addEventListener('visibilitychange', resumeScreen)
    timer = setInterval(() => {
      now.value = Date.now()
      if (demo.value || document.hidden) return
      if (
        scanRunning.value &&
        (scanning.value || (autoRefresh.value && trading.value)) &&
        now.value >= nextProgress
      )
        checkProgress()
      if (autoRefresh.value && now.value >= nextRefresh) load()
      else autoScan()
    }, 1000)
  })
  onUnmounted(() => {
    disposed = true
    if (timer) clearInterval(timer)
    document.removeEventListener('fullscreenchange', updateFullscreen)
    document.removeEventListener('visibilitychange', resumeScreen)
  })
</script>

<template>
  <div ref="root" class="quant-screen" :class="{ 'motion-off': !motion, 'is-demo': demo }">
    <div class="screen-grid-bg"></div>
    <header class="screen-header">
      <div class="screen-brand">
        <div class="brand-mark"><TrendCharts /></div>
        <div
          ><div class="brand-overline">RALLY SNIPER <span>/ QUANT TERMINAL</span></div
          ><h1>主升浪<span>量化作战台</span><b>PRO</b></h1></div
        >
      </div>
      <nav class="screen-nav" aria-label="业务导航">
        <span class="active">作战总览</span><button @click="go('opportunity')">策略选股</button
        ><button @click="go('sell')">持仓风控</button
        ><button @click="go('outcomes')">信号验证</button>
      </nav>
      <div class="header-tools">
        <span class="screen-clock">{{ clock }} <small>CST</small></span>
        <button
          class="icon-button"
          :aria-label="fullscreen ? '退出全屏' : '进入全屏'"
          :title="fullscreen ? '退出全屏' : '进入全屏'"
          @click="toggleFullscreen"
          ><component :is="fullscreen ? ScaleToOriginal : FullScreen"
        /></button>
        <button
          class="icon-button"
          title="返回盯盘总览"
          aria-label="返回盯盘总览"
          @click="go('overview')"
          ><SwitchButton
        /></button>
      </div>
    </header>

    <div class="screen-toolbar">
      <div class="toolbar-status"
        ><span class="status-light" :class="{ warn: failures.length && !demo }"></span
        ><strong>{{ demo ? '演示模式 · 全部为示例' : market?.label || '市场状态待连接' }}</strong
        ><span class="toolbar-divider">/</span
        ><span
          >信号数据日 <b>{{ dataDate }}</b></span
        ><span class="toolbar-divider">/</span><span>{{ syncLabel }}</span></div
      >
      <div class="toolbar-actions">
        <div class="mode-switch" aria-label="数据模式"
          ><button :class="{ active: !demo }" @click="demo = false">实盘</button
          ><button :class="{ active: demo }" @click="demo = true">演示</button></div
        >
        <button class="text-button" :aria-pressed="motion" @click="motion = !motion"
          ><component :is="motion ? VideoPause : VideoPlay" />{{
            motion ? '暂停动效' : '开启动效'
          }}</button
        >
        <button class="scan-button" :disabled="demo || loading || scanRunning" @click="runScan()"
          ><Compass :class="{ spinning: scanRunning }" />{{
            scanRunning ? '引擎扫描中' : '启动全市场扫描'
          }}</button
        >
      </div>
    </div>
    <div v-if="demo" class="demo-banner"
      ><View />演示预览 · 行情、信号、图表均为示例数据 · 示例交易日 {{ demoDate
      }}<span>切换「实盘」连接你的指标引擎</span></div
    >
    <div v-else-if="failures.length" class="connection-banner"
      ><Warning />{{ failures.join(' / ') }} 读取失败，相关数据已暂停展示。<button
        :disabled="loading"
        @click="load"
        >重新连接 ↗</button
      ></div
    >

    <section class="screen-metrics" aria-label="扫描统计">
      <article class="metric-card cyan"
        ><div class="metric-label"><Aim />候选处理进度<span>SCAN COVERAGE</span></div
        ><div class="metric-value"
          >{{ scanData?.scanned?.toLocaleString() ?? '—'
          }}<small>/ {{ scanData?.candidates?.toLocaleString() || '—' }}</small
          ><div class="metric-spark"
            ><i
              v-for="i in 18"
              :key="i"
              :style="{ height: `${12 + ((i * 7) % 23)}px`, animationDelay: `${i * 0.12}s` }"
            ></i></div></div
        ><div class="metric-foot"
          ><span>{{
            scanRunning ? '扫描任务运行中' : complete ? '含因缺数据跳过的标的' : '暂无已完成扫描'
          }}</span
          ><b>{{ scanData?.candidates ? fmt(progress, 1) + '%' : '—' }}</b></div
        ><div class="metric-progress"><i :style="{ width: `${progress}%` }"></i></div
      ></article>
      <article class="metric-card violet"
        ><div class="metric-label"><Collection />策略命中<span>STRATEGY MATCH</span></div
        ><div class="metric-value"
          >{{ complete ? marketSignals.length.toString().padStart(2, '0') : '—'
          }}<small>条信号</small><Aim class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span
            ><template v-if="complete"
              >观察 {{ marketSignals.filter((s) => s.stage === 'watch').length }} · 触发
              {{ marketSignals.filter((s) => s.stage === 'trigger').length }}</template
            ><template v-else>{{
              scanRunning
                ? '扫描中'
                : scanData?.outcome === 'paused'
                  ? '策略暂停'
                  : scanData?.outcome === 'failed'
                    ? '扫描失败'
                    : '等待扫描'
            }}</template></span
          ><b>{{ warnings ? '条件缺失' : '全市场战法' }}</b></div
        ></article
      >
      <article class="metric-card rose"
        ><div class="metric-label"><TopRight />弱转强候选<span>ENTRY WATCH</span></div
        ><div class="metric-value"
          >{{
            demo ||
            (intraData?.enabled &&
              intraData.prepared &&
              !intraData.error &&
              now - marketSyncedAt <= 60000)
              ? buyItems.length.toString().padStart(2, '0')
              : '—'
          }}<small>条有效确认</small><Lightning class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span>{{
            demo
              ? '示例突破确认'
              : !intraData
                ? '等待当日数据'
                : !intraData.enabled
                  ? '未开启'
                  : intraData.error || intraData.gate
                    ? intraData.error || intraData.gate
                    : trading
                      ? '仅显示当日新鲜确认'
                      : '非交易时段 · 不显示可执行买点'
          }}</span
          ><b>待验证规则</b></div
        ></article
      >
      <article class="metric-card green"
        ><div class="metric-label"><Umbrella />持仓提醒<span>RISK GUARD</span></div
        ><div class="metric-value"
          >{{ riskReady || sellData.length ? sellData.length.toString().padStart(2, '0') : '—'
          }}<small>条当日提醒</small><CircleCheck class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span
            >已标记
            {{ demo ? demoHoldings.length : (sellStatus?.holdings.length ?? '—') }} 只持仓</span
          ><b>{{ riskLabel }}</b></div
        ></article
      >
    </section>

    <main class="screen-main">
      <aside class="screen-left">
        <section class="terminal-panel engines-panel">
          <div class="panel-heading"
            ><h2><i></i>指标引擎矩阵</h2><span>ENGINE MATRIX</span></div
          >
          <button
            v-for="(engine, i) in engines"
            :key="engine.name"
            class="engine-card"
            :class="engine.tone"
            @click="go(engine.path)"
          >
            <div class="engine-number">0{{ i + 1 }}</div
            ><div class="engine-icon"><component :is="engine.icon" /></div
            ><div class="engine-copy"
              ><h3>{{ engine.name }}</h3
              ><p>{{ engine.sub }}</p
              ><span><i></i>{{ engine.state }}</span></div
            ><div class="engine-count"
              >{{ engine.count ?? '—' }}<small>{{ engine.unit }}</small></div
            ><TopRight class="engine-arrow" />
          </button>
          <button class="engine-settings" @click="go('settings')"
            ><Operation />配置我的指标与扫描规则<Right
          /></button>
        </section>
        <section class="terminal-panel holdings-panel">
          <div class="panel-heading"
            ><h2><i></i>持仓实时跟踪</h2
            ><span
              >{{ demo ? '示例' : scanDate }} ·
              {{ !demo && failures.includes('持仓行情') ? '—' : holdingData.length }} 只</span
            ></div
          >
          <div v-if="!holdingData.length" class="holding-empty">{{
            failures.includes('持仓行情')
              ? '持仓行情连接失败'
              : loading
                ? '正在同步持仓'
                : '暂无标记持仓'
          }}</div>
          <div class="holding-list">
            <div v-for="row in holdingData" :key="row.code" class="holding-row">
              <div class="holding-name"
                ><strong>{{ row.name }}</strong
                ><small>{{ row.code }}</small></div
              >
              <div class="holding-quote">
                <strong>{{ fmt(row.price) }}</strong>
                <span
                  :class="
                    row.change_pct == null ? '' : row.change_pct >= 0 ? 'rose-text' : 'green-text'
                  "
                  >{{ pct(row.change_pct) }}</span
                >
              </div>
              <div class="holding-time" :class="{ stale: row.quote_status === 'stale' }">
                <span>{{ demo ? '示例' : quoteLabels[row.quote_status] }}</span><small>{{
                  quoteTime(row.quote_time) || '—'
                }}</small>
              </div>
            </div>
          </div>
        </section>
        <section class="terminal-panel sentiment-panel">
          <div class="panel-heading"
            ><h2><i></i>收盘情绪参考</h2
            ><span>{{
              normalizeDate(mood?.date) ||
              (sentiment?.date ? '上次 ' + normalizeDate(sentiment.date) : 'WAITING')
            }}</span></div
          >
          <div class="mood-header"
            ><div
              ><span class="micro-label">MARKET SENTIMENT</span
              ><h3>{{
                mood?.state || (sentiment?.date ? '待补收盘数据' : '等待情绪快照')
              }}</h3></div
            ><div class="mood-coef"
              >×{{ mood ? fmt(mood.coef, 2) : '—' }}<small>参考系数</small></div
            ></div
          >
          <p v-if="!mood" class="panel-note">{{
            sentiment?.error || (closeDate ? '等待 ' + closeDate + ' 收盘数据' : '等待交易日历')
          }}</p>
          <template v-else>
            <div class="mood-spectrum"><i></i><i></i><i></i><i></i><i></i><i></i></div
            ><div class="spectrum-labels"><span>冰点 / 退潮</span><span>发酵 / 高潮</span></div>
            <div class="mood-factors"
              ><div
                ><span>日线估算涨停</span
                ><b>{{ mood?.factors.n_zt ?? '—' }}<small>家</small></b></div
              ><div
                ><span>收盘溢价</span
                ><b :class="(mood?.factors.premium ?? 0) < 0 ? 'green-text' : 'rose-text'">{{
                  pct(mood?.factors.premium)
                }}</b></div
              ><div
                ><span>涨跌家数比</span><b>{{ fmt(mood?.factors.ad) }}</b></div
              ><div
                ><span>最高连板</span
                ><b>{{ mood?.factors.max_streak ?? '—' }}<small>板</small></b></div
              ></div
            >
            <p class="panel-note">{{ mood.reasons?.[0] }}</p>
          </template>
        </section>
      </aside>

      <div class="screen-center">
        <section class="terminal-panel radar-panel">
          <div class="panel-heading"
            ><h2><i></i>全市场信号雷达</h2
            ><strong v-if="breadth" class="breadth-label">{{ breadth }}</strong
            ><span v-else class="live-label"
              ><i></i
              >{{ demo ? 'DEMO PREVIEW' : scanRunning ? 'SCANNING' : 'SIGNAL MONITOR' }}</span
            ></div
          >
          <div class="radar-content">
            <div class="radar-info"
              ><span class="micro-label">MULTI-FACTOR SCANNER</span
              ><h2
                >{{ scanRunning ? '全市场扫描中' : '全市场扫描'
                }}<span>{{
                  scanRunning
                    ? `${fmt(progress, 1)}%`
                    : scanData?.market_regime?.label || '等待市场快照'
                }}</span></h2
              ><p
                >{{ enabledNames
                }}<template v-if="scanData?.market_regime?.date">
                  · 指数 {{ normalizeDate(scanData.market_regime.date) }}</template
                ><br />{{ dataDate }} ·
                {{ complete ? marketSignals.length + ' 条策略信号' : '等待有效结果' }}<br />
                扫描溢价 {{ pct(scanData?.ignition?.median) }} / 门槛
                {{ pct(scanData?.ignition?.threshold) }} · 涨停
                {{ scanData?.ignition?.today_zt ?? '—' }} 家</p
              ><div class="radar-state"
                ><span class="status-light"></span
                >{{
                  scanRunning
                    ? '扫描中'
                    : scanData?.outcome === 'paused'
                      ? '策略暂停 · 详见候选池'
                      : scanData?.outcome === 'failed'
                        ? '扫描失败'
                        : warnings
                          ? `缺少${warnings}数据`
                          : complete
                            ? '扫描快照'
                            : '等待扫描'
                }}</div
              ><div class="radar-run-info"
                ><span
                  >最近扫描 <b>{{ timeOnly(scanData?.last_scan) }}</b></span
                ><span
                  >耗时
                  <b>{{
                    scanData?.last_scan && !scanRunning ? fmt(scanData.last_duration, 1) + 's' : '—'
                  }}</b></span
                ></div
              ></div
            >
            <div
              class="radar-visual"
              aria-label="信号扫描雷达动画，点位代表候选标的，不表示地理位置"
            >
              <div class="radar-orbit orbit-outer"></div><div class="radar-orbit orbit-inner"></div
              ><div class="radar-disc"
                ><div class="radar-cross horizontal"></div><div class="radar-cross vertical"></div
                ><div class="radar-sweep"></div><div class="radar-ring ring-1"></div
                ><div class="radar-ring ring-2"></div><div class="radar-ring ring-3"></div
                ><span
                  v-for="(dot, i) in radarDots"
                  :key="dot.key"
                  class="radar-dot"
                  :style="{ left: `${dot.x}%`, top: `${dot.y}%`, animationDelay: `${i * 0.6}s` }"
                  :title="`${dot.name} ${dot.code}`"
                ></span
                ><div class="radar-core"><Aim /></div></div
              ><span class="radar-coordinate coord-top">N / 000</span
              ><span class="radar-coordinate coord-bottom"
                >SIGNAL FIELD ·
                {{ complete ? String(marketSignals.length).padStart(2, '0') : '—' }}</span
              >
            </div>
          </div>
          <div class="pipeline"
            ><span><i class="cyan-dot"></i>行情接入</span><b></b
            ><span><i class="violet-dot"></i>指标筛选</span><b></b
            ><span><i class="amber-dot"></i>信号确认</span><b></b
            ><span><i class="green-dot"></i>风险校验</span></div
          >
        </section>

        <section class="terminal-panel candidates-panel">
          <div class="panel-heading"
            ><h2
              ><i></i>策略候选池
              <em
                >主策略 {{ complete ? marketSignals.length : '—' }} · 优选
                {{ failures.includes('同日优选') && !demo
                  ? '—'
                  : `策略${observations.filter((s) => s.stage_label === '策略命中').length}+低吸${observations.filter((s) => s.stage_label === '水下爆量低吸').length}+补位${observations.filter((s) => s.stage_label === '技术补位·仅观察').length}` }}</em
              ></h2
            ><span v-if="!demo && scanInterval">{{
              autoRefresh ? '盘中每 ' + intervalLabel + ' 扫描' : '自动扫描暂停'
            }}</span>
            <button class="panel-link" @click="go('opportunity')">查看全部 <TopRight /></button
          ></div>
          <div v-if="!demo && filterLabel" class="panel-note">主策略 · {{ filterLabel }}</div>
          <div class="candidate-toolbar"
            ><div class="filter-tabs"
              ><button :class="{ active: selectedFilter === 'all' }" @click="selectedFilter = 'all'"
                >全部信号</button
              ><button
                :class="{ active: selectedFilter === 'trigger' }"
                @click="selectedFilter = 'trigger'"
                >已触发</button
              ><button
                :class="{ active: selectedFilter === 'watch' }"
                @click="selectedFilter = 'watch'"
                >观察中</button
              ></div
            ><label class="candidate-search"
              ><Search /><input
                v-model="search"
                aria-label="搜索股票或策略"
                placeholder="代码 / 名称 / 策略" /></label
          ></div>
          <div class="candidate-table-wrap"
            ><table class="candidate-table"
              ><thead
                ><tr
                  ><th>标的 / 代码</th><th>策略 / 来源</th><th>扫描价</th><th>扫描涨跌幅</th
                  ><th>量比 / 换手</th><th>状态</th></tr
                ></thead
              ><tbody v-for="group in candidateGroups" :key="group.label">
                <tr v-if="observations.length" class="candidate-group"
                  ><td colspan="6">{{ group.label }} · {{ group.rows.length }} 条</td></tr
                >
                <tr
                  v-for="signal in group.rows"
                  :key="signalKey(signal)"
                  :class="{ selected: selected === signal }"
                  tabindex="0"
                  @click="selectedKey = signalKey(signal)"
                  @keydown.enter="selectedKey = signalKey(signal)"
                  ><td
                    ><strong>{{ signal.name }}</strong
                    ><small
                      >{{ signal.code }} ·
                      {{ quoteTime(signal.quote_time) || normalizeDate(signal.date) }}</small
                    ></td
                  ><td
                    ><span class="strategy-tag">{{ signal.strategy }}</span>
                    <small v-if="'box_top_note' in signal && signal.box_top_note" class="rose-text">{{ signal.box_top_note }}</small></td
                  ><td class="numeric"
                    >{{ fmt(signal.price) }}
                    <small v-if="signal.defense">防守 {{ fmtDefense(signal.defense) }}</small>
                    <small v-if="signal.strategy === '洗盘反包' && signal.limit_price"
                      >封板 {{ fmt(signal.limit_price) }}</small
                    ></td
                  ><td
                    class="numeric"
                    :class="signal.change_pct >= 0 ? 'rose-text' : 'green-text'"
                    >{{ pct(signal.change_pct) }}</td
                  ><td class="numeric"
                    >{{ fmt(signal.volume_ratio)
                    }}<small>{{
                      signal.turnover == null ? '—' : fmt(signal.turnover) + '%'
                    }}</small></td
                  ><td
                    ><span
                      class="signal-tag"
                      :class="signal.stage === 'trigger' ? 'trigger' : 'watch'"
                      ><i></i
                      >{{
                        exitCodes.has(signal.code)
                          ? '持仓要跑'
                          : signal.sealed
                            ? '已封板 · 仅观察'
                            : signal.stage_label ||
                              (signal.stage === 'trigger' ? '已触发' : '观察中')
                      }}</span
                    ></td
                  ></tr
                ></tbody
              ></table
            ><div v-if="!filteredSignals.length" class="screen-empty"
              ><Compass /><p>{{
                search || selectedFilter !== 'all'
                  ? '没有符合筛选条件的标的'
                  : loading
                    ? '正在连接你的指标引擎…'
                    : scanNote
              }}</p
              ><span>{{
                warnings ? `缺少${warnings}数据` : '优选仅展示信号数据日的观察记录'
              }}</span></div
            ></div
          >
          <div class="candidate-footer"
            ><span
              ><i class="status-light"></i
              >{{
                warnings
                  ? `缺少${warnings}数据 · 仅供观察`
                  : marketSignals.length
                    ? scanData?.note || '点击标的查看走势'
                    : scanNote
              }}</span
            ><span>观察信号不等于买点</span></div
          >
        </section>
      </div>

      <aside class="screen-right">
        <section class="terminal-panel alerts-panel">
          <div class="panel-heading"
            ><h2><i></i>买卖信号台</h2
            ><span class="live-label"><i></i>{{ demo ? 'DEMO' : 'ALERT CENTER' }}</span></div
          >
          <div class="alerts-scroll" aria-live="polite">
            <p v-if="!demo && (intraData?.error || intraData?.gate)" class="panel-note">
              弱转强 · {{ intraData.error || intraData.gate }}
            </p>
            <article v-for="item in entries" :key="signalKey(item)" class="trade-alert buy-alert">
              <div class="alert-top"
                ><span><TopRight />买入候选 · {{ item.strategy }}</span>
                <time>{{ quoteTime(item.quote_time) }}</time></div
              >
              <div class="alert-stock"
                ><h3
                  >{{ item.name }}<small>{{ item.code }}</small></h3
                >
                <strong>{{ fmt(item.price) }}</strong></div
              >
              <p>{{ item.reasons.join(' · ') }}</p>
              <div class="alert-prices"
                ><span
                  >触发价<b>{{ fmt(item.price) }}</b></span
                >
                <span
                  >防守位<b>{{ fmtDefense(item.defense) }}</b></span
                ></div
              >
              <div class="alert-date">扫描时点参考 · 报价超过 90 秒自动撤下</div>
            </article>
            <article v-for="item in buyItems" :key="item.code" class="trade-alert buy-alert"
              ><div class="alert-top"
                ><span
                  ><TopRight />{{
                    exitCodes.has(item.code) ? '持仓要跑 · 风控优先' : '买入候选'
                  }}</span
                ><time>{{ timeOnly(item.quote_time) }}</time></div
              ><div class="alert-stock"
                ><h3
                  >{{ item.name }}<small>{{ item.code }}</small></h3
                ><strong>{{ fmt(item.price) }}</strong></div
              ><p>{{ item.note }}</p
              ><div class="alert-prices"
                ><span
                  >触发价<b>{{ fmt(item.trigger_price) }}</b></span
                ><span
                  >最高接受<b>{{ fmt(item.max_buy) }}</b></span
                ><span
                  >防守价<b>{{ fmtDefense(item.defense) }}</b></span
                ></div
              ><div class="alert-date"
                >{{ normalizeDate(intraData?.date) }} ·
                {{ demo ? '示例信号' : '规则待验证 · 仅候选提醒' }}</div
              ></article
            >
            <article
              v-for="item in displaySellData"
              :key="`${item.code}-${item.strategy}-${item.level}-${item.time}`"
              class="trade-alert sell-alert"
              ><div class="alert-top"
                ><span
                  ><BottomRight v-if="item.level !== '观察'" />{{
                    historical
                      ? '上个交易日记录 · ' + (item.history_label || item.level)
                      : item.history_label
                      ? '当日记录 · ' + item.history_label
                      : (item.price_stage ?? 0) >= 2
                        ? '风险升级'
                        : item.level === '观察'
                          ? '持仓观察'
                          : `${item.exit_alert ? '要跑 · ' : '卖出'}${item.level}`
                  }}</span
                ><time>{{ quoteTime(item.quote_time) || timeOnly(item.time) }}</time></div
              ><div class="alert-stock"
                ><h3
                  >{{ item.name }}<small>{{ item.code }}</small></h3
                ><strong>{{ fmt(item.price) }}</strong></div
              ><p>{{ item.reasons.join(' · ') }}</p
              ><div class="alert-date"
                >{{ normalizeDate(item.date) || '日期未知' }} · {{ item.strategy }} ·
                {{
                  item.level === '观察' ? '跟踪中' : item.level === '确认' ? '确认信号' : '盘中预警'
                }}</div
              ></article
            >
            <div
              v-if="!entries.length && !buyItems.length && !displaySellData.length"
              class="screen-empty alert-empty"
              ><CircleCheck /><p>{{
                !riskReady
                  ? `持仓风控 · ${riskLabel}`
                  : trading
                    ? '等待当日买卖信号'
                    : '今日暂无有效买卖提示'
              }}</p
              ><span>{{
                trading ? scanNote : '非交易时段不显示实时买点，持仓展示当日提醒记录'
              }}</span></div
            >
          </div>
          <button class="alert-bottom" @click="go('sell')">查看持仓纪律与关键价位 <Right /></button>
        </section>

        <section class="terminal-panel event-panel">
          <div class="panel-heading"
            ><h2><i></i>运行事件与站内信</h2>
            <button class="text-button" :disabled="demo" @click="openInbox()">全部站内信 <Right /></button></div
          >
          <div class="event-list"
            ><template v-if="demo"
              ><div class="event-row"
                ><time>10:36:28</time><span class="rose-text">CONFIRM</span
                ><p>天山铝业 · 新行情突破确认</p></div
              ><div class="event-row"
                ><time>10:36:20</time><span class="cyan-text">SCANNED</span
                ><p>全市场扫描结束 · 6 条候选</p></div
              ><div class="event-row"
                ><time>10:35:06</time><span class="green-text">WARNING</span
                ><p>宁德时代 · 生命线盘中预警</p></div
              ><div class="event-row"
                ><time>10:34:30</time><span class="violet-text">FACTOR</span
                ><p>通达信指标快照就绪</p></div
              ></template
            ><template v-else
              ><div v-for="event in eventLog.slice(0, 4)" :key="event.id" class="event-row"
                ><time>{{ event.time }}</time
                ><span :class="`${event.tone}-text`">SYSTEM</span><p>{{ event.message }}</p></div
              ><button
                v-for="notice in notices.slice(0, 3)"
                :key="notice.id"
                class="event-row notice-row"
                @click="openInbox(notice)"
                ><time>{{ normalizeDate(notice.time) }} {{ timeOnly(notice.time) }}</time
                ><span class="violet-text">阅读全文</span>
                <div><p>{{ notice.title }}</p><p class="notice-excerpt">{{ notice.email_body ?? notice.body }}</p></div></button
              ></template
            ><span class="terminal-cursor">› <i></i></span
          ></div>
        </section>
      </aside>

      <section class="terminal-panel chart-panel">
        <div class="panel-heading"
          ><h2
            ><i></i>标的走势 <em>{{ selected?.name || '待选择' }} {{ selected?.code }}</em></h2
          ><span
            >{{
              demo
                ? '示例走势'
                : chartRows.length &&
                    normalizeDate(chartRows.at(-1)?.date) === normalizeDate(selected?.date)
                  ? '近 60 日日线（含扫描快照）'
                  : '历史日线（不含扫描快照）'
            }}
            / <b class="cyan-text">收盘 / 扫描价</b> / <b class="violet-text">MA20</b></span
          ></div
        >
        <div class="chart-body"
          ><div class="chart-summary"
            ><strong :class="(selected?.change_pct || 0) >= 0 ? 'rose-text' : 'green-text'">{{
              fmt(selected?.price)
            }}</strong
            ><span :class="(selected?.change_pct || 0) >= 0 ? 'rose-text' : 'green-text'">{{
              pct(selected?.change_pct)
            }}</span
            ><small>{{
              selected
                ? `扫描 ${normalizeDate(selected.date)} ${quoteTime(selected.quote_time)}`
                : '点击候选标的加载日线'
            }}</small
            ><span class="chart-reason">{{
              selected?.reasons?.[0] || '等待信号进入候选池'
            }}</span></div
          ><div class="price-chart"
            ><svg
              v-if="chartValues.length"
              viewBox="0 0 600 145"
              preserveAspectRatio="none"
              role="img"
              aria-label="所选标的收盘价与 MA20 走势图"
            >
              <defs>
                <linearGradient id="screen-chart-fill" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="#42e8df" stop-opacity=".18" />
                  <stop offset="100%" stop-color="#42e8df" stop-opacity="0" />
                </linearGradient>
              </defs>
              <path
                v-for="y in [20, 55, 90, 125]"
                :key="y"
                :d="`M0 ${y} H600`"
                stroke="#1a2736"
                stroke-dasharray="3 5"
              />
              <path
                :d="chartPath('ma20')"
                fill="none"
                stroke="#a491ef"
                stroke-width="1.5"
                stroke-dasharray="5 4"
              />
              <path
                :d="chartPath('close')"
                fill="none"
                stroke="#42e8df"
                stroke-width="2"
                class="chart-line"
              /></svg
            ><div v-else class="chart-placeholder">{{
              chartLoading
                ? '正在读取日线…'
                : chartError
                  ? '日线读取失败，请重新选择标的'
                  : '暂无走势数据'
            }}</div
            ><div class="chart-axis"
              ><span>{{ chartRows[0]?.date || '—' }}</span
              ><span>{{ chartRows[chartRows.length - 1]?.date || '—' }}</span></div
            ></div
          ></div
        >
      </section>
      <section class="terminal-panel system-panel"
        ><div class="panel-heading"
          ><h2><i></i>执行状态</h2><span>SYSTEM HEALTH</span></div
        ><div class="system-items"
          ><div
            ><span><Refresh />大屏刷新</span><b v-if="demo">演示模式</b>
            <button v-else :aria-pressed="autoRefresh" @click="autoRefresh = !autoRefresh"
              >{{ !autoRefresh ? '已暂停' : trading ? '30s 刷新' : '15 分钟自动'
              }}<i :class="{ enabled: autoRefresh }"></i></button></div
          ><div
            ><span><Compass />标的池盯盘</span
            ><b>{{
              demo
                ? '演示运行中'
                : monitor?.running && monitor.enabled
                  ? '运行中'
                  : monitor
                    ? '未开启'
                    : '未连接'
            }}</b></div
          ><div
            ><span><Message />邮件通道</span
            ><b>{{
              demo
                ? '演示就绪'
                : monitor?.email_configured
                  ? '已配置'
                  : monitor
                    ? '未配置'
                    : '未连接'
            }}</b></div
          ></div
        ><button class="system-link" @click="go('settings')">管理监控与通知 <TopRight /></button
      ></section>
    </main>
    <footer class="screen-footer"
      ><span><i class="status-light"></i>RALLY SNIPER <b>独立思考 · 严守纪律</b></span
      ><span
        >{{
          demo ? 'DEMO · 全部数据为示例' : `最近同步 ${lastSync ? dateTime.format(lastSync) : '—'}`
        }}<em>信号仅供盯盘参考 · 不自动下单</em></span
      ><span class="screen-version">{{ versionLabel }}</span></footer
    >
    <NoticeInbox
      v-model="inboxVisible"
      :initial-notice="selectedNotice"
      :append-to="root"
    />
  </div>
</template>

<style scoped src="./screen.css"></style>
