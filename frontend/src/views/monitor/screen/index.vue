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
    type ScanSnapshot,
    type ScreenKline,
    type ScreenStrategy,
    type SellStatus,
    type TdxSnapshot
  } from '@/api/screen'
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
    demoIntraday,
    demoKline,
    demoSell,
    demoSentiment,
    demoSignals,
    demoSnapshot
  } from './demo'
  import { activeBuyItems, normalizeDate } from './signals'

  defineOptions({ name: 'MonitorScreen' })
  const router = useRouter()
  const root = ref<HTMLElement>()
  const demo = ref(false)
  const motion = ref(true)
  const autoRefresh = ref(true)
  const loading = ref(false)
  const scanning = ref(false)
  const fullscreen = ref(false)
  const now = ref(Date.now())
  const lastSync = ref(0)
  const marketSyncedAt = ref(0)
  const failures = ref<string[]>([])
  const market = ref<MarketStatus | null>(null)
  const snapshot = ref<ScanSnapshot | null>(null)
  const signals = ref<MarketSignal[]>([])
  const monitor = ref<MonitorStatus | null>(null)
  const sellStatus = ref<SellStatus | null>(null)
  const sellSignals = ref<SellSignal[]>([])
  const intraday = ref<IntradayWzqStatus | null>(null)
  const sentiment = ref<SentimentPanel | null>(null)
  const tdx = ref<TdxSnapshot | null>(null)
  const strategies = ref<ScreenStrategy[]>([])
  const notices = ref<NoticeItem[]>([])
  const selectedKey = ref('')
  const selectedFilter = ref('all')
  const search = ref('')
  const kline = ref<ScreenKline[]>([])
  const chartLoading = ref(false)
  const chartError = ref(false)
  const eventLog = ref<{ id: number; time: string; message: string; tone: string }[]>([])
  let timer: ReturnType<typeof setInterval> | undefined
  let disposed = false
  let chartRequest = 0
  let nextRefresh = Date.now() + 30000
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
  const scanData = computed(() => (demo.value ? demoSnapshot : snapshot.value))
  const scanRunning = computed(() => !demo.value && (scanning.value || snapshot.value?.running))
  const marketSignals = computed(() => (demo.value ? demoSignals : signals.value))
  const intraData = computed(() => (demo.value ? demoIntraday : intraday.value))
  const sellData = computed(() => {
    if (demo.value) return demoSell
    const today = normalizeDate(market.value?.date)
    if (!today || failures.value.includes('市场状态') || failures.value.includes('卖出信号'))
      return []
    return sellSignals.value.filter((item) => normalizeDate(item.date) === today)
  })
  const mood = computed(() => (demo.value ? demoSentiment : sentiment.value))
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
  const filteredSignals = computed(() =>
    marketSignals.value.filter(
      (s) =>
        (selectedFilter.value === 'all' || s.stage === selectedFilter.value) &&
        (!search.value || `${s.name}${s.code}${s.strategy}`.includes(search.value.trim()))
    )
  )
  const signalKey = (s: MarketSignal) => `${s.code}-${s.strategy}`
  const selected = computed(
    () =>
      filteredSignals.value.find((s) => signalKey(s) === selectedKey.value) ||
      filteredSignals.value[0]
  )
  const chartRows = computed(() => (demo.value ? (selected.value ? demoKline : []) : kline.value))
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
    const enabled = (names: string[]) =>
      strategies.value.some((s) => names.includes(s.name) && s.enabled)
    return [
      {
        name: '主升浪战法',
        sub: '洗盘反包 / 量价结构',
        icon: TrendCharts,
        tone: 'cyan',
        count: marketSignals.value.length,
        state: demo.value || enabled(['洗盘反包', '涨停回调', '强势续攻']) ? '已启用' : '未启用',
        path: 'opportunity'
      },
      {
        name: '通达信指标',
        sub: '鬼手 / 抄底 / 减仓',
        icon: Compass,
        tone: 'violet',
        count: demo.value ? 12 : tdx.value ? Object.keys(tdx.value.signals || {}).length : null,
        state: demo.value
          ? '快照就绪'
          : tdx.value?.computing
            ? '计算中'
            : tdx.value?.date
              ? '快照就绪'
              : '等待数据',
        path: 'strategies'
      },
      {
        name: '盘中弱转强',
        sub: '收复均价 / 突破确认',
        icon: Lightning,
        tone: 'amber',
        count: intraData.value?.items.length ?? null,
        state: intraData.value?.enabled ? '已启用 · 待验证' : '未启用',
        path: 'opportunity'
      },
      {
        name: '持仓风控',
        sub: '生命线 / 破位离场',
        icon: CircleCheck,
        tone: 'green',
        count: sellData.value.length,
        state: demo.value || sellStatus.value?.enabled ? '已启用' : '未启用',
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
  const pct = (value?: number | null) =>
    value == null ? '—' : `${value > 0 ? '+' : ''}${fmt(value)}%`
  const timeOnly = (value?: string | null) =>
    value?.match(/[0-9]{2}:[0-9]{2}(?::[0-9]{2})?/)?.[0] || '—'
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
        if (name === '盘中确认') intraday.value = null
        if (name === '卖出信号') sellSignals.value = []
      }
    }
    await Promise.allSettled([
      source('市场状态', screenApi.market, (d) => {
        market.value = d
        marketSyncedAt.value = Date.now()
      }),
      source('全市场扫描', screenApi.scan, (d) => {
        snapshot.value = d.snapshot
        signals.value = d.signals || []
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
      source('盘中确认', screenApi.intraday, (d) => {
        intraday.value = d
      }),
      source('情绪周期', screenApi.sentiment, (d) => {
        sentiment.value = d?.factors ? d : null
      }),
      source('通达信指标', screenApi.tdx, (d) => {
        tdx.value = d
      }),
      source('指标配置', screenApi.strategies, (d) => {
        strategies.value = d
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
        failed.length ? `数据通道异常：${failed.join('、')}` : '数据通道就绪，指标快照已同步',
        failed.length ? 'amber' : 'cyan'
      )
    loading.value = false
    nextRefresh = Date.now() + 30000
    if (refreshAfterScan) {
      refreshAfterScan = false
      load()
    }
  }
  // 信号接口可能回退到落盘快照，扫描进度单独从内存状态读取。
  let checkingProgress = false
  async function checkProgress() {
    if (checkingProgress || loading.value) return
    checkingProgress = true
    nextProgress = Date.now() + 3000
    try {
      const { scan } = await screenApi.progress()
      if (disposed || !scanRunning.value || loading.value) return
      if (scan.running) snapshot.value = scan
      else if (!scanning.value) await load()
    } catch {
      log('扫描进度暂不可用，等待下一次刷新', 'amber')
    } finally {
      checkingProgress = false
    }
  }
  async function runScan() {
    if (scanRunning.value || demo.value || loading.value) return
    scanning.value = true
    log('已发起全市场扫描，等待引擎返回')
    try {
      const result = await screenApi.runScan()
      if (result.success) {
        log('全市场扫描完成，正在同步候选信号')
        ElMessage.success('扫描完成')
      } else {
        const reason = result.reason || result.error || '扫描未完成，请查看全市场机会页'
        log(reason, 'amber')
        ElMessage.warning(reason)
      }
    } catch {
      log('扫描请求未完成，引擎可能仍在运行，请查看扫描状态', 'amber')
      ElMessage.warning('扫描请求未完成，请查看扫描状态')
    } finally {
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
  watch(() => `${demo.value}:${selected.value?.code || ''}`, loadChart)
  watch(demo, (value) => {
    selectedFilter.value = 'all'
    selectedKey.value = ''
    search.value = ''
    if (!value) load()
  })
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
    document.addEventListener('fullscreenchange', updateFullscreen)
    timer = setInterval(() => {
      now.value = Date.now()
      if (demo.value || document.hidden) return
      if (scanRunning.value && (autoRefresh.value || scanning.value) && now.value >= nextProgress)
        checkProgress()
      if (autoRefresh.value && now.value >= nextRefresh) load()
    }, 1000)
  })
  onUnmounted(() => {
    disposed = true
    if (timer) clearInterval(timer)
    document.removeEventListener('fullscreenchange', updateFullscreen)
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
        <button class="scan-button" :disabled="demo || loading || scanRunning" @click="runScan"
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
      ><Warning />{{ failures.join(' / ') }} 读取失败，保留已收到的快照；提示以原始日期为准。<button
        :disabled="loading"
        @click="load"
        >重新连接 ↗</button
      ></div
    >

    <section class="screen-metrics" aria-label="扫描统计">
      <article class="metric-card cyan"
        ><div class="metric-label"><Aim />已扫描标的<span>SCAN COVERAGE</span></div
        ><div class="metric-value"
          >{{ scanData ? scanData.scanned.toLocaleString() : '—'
          }}<small>/ {{ scanData?.candidates?.toLocaleString() || '—' }}</small
          ><div class="metric-spark"
            ><i
              v-for="i in 18"
              :key="i"
              :style="{ height: `${12 + ((i * 7) % 23)}px`, animationDelay: `${i * 0.12}s` }"
            ></i></div></div
        ><div class="metric-foot"
          ><span>{{ scanRunning ? '扫描任务运行中' : '最近一次扫描快照' }}</span
          ><b>{{ fmt(progress, 1) }}%</b></div
        ><div class="metric-progress"><i :style="{ width: `${progress}%` }"></i></div
      ></article>
      <article class="metric-card violet"
        ><div class="metric-label"><Collection />策略命中<span>STRATEGY MATCH</span></div
        ><div class="metric-value"
          >{{ demo || snapshot ? marketSignals.length.toString().padStart(2, '0') : '—'
          }}<small>条信号</small><Aim class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span
            >观察 {{ marketSignals.filter((s) => s.stage !== 'trigger').length }} · 触发
            {{ marketSignals.filter((s) => s.stage === 'trigger').length }}</span
          ><b>多指标筛选</b></div
        ></article
      >
      <article class="metric-card rose"
        ><div class="metric-label"><TopRight />买入候选提示<span>ENTRY WATCH</span></div
        ><div class="metric-value"
          >{{ demo || intraday ? buyItems.length.toString().padStart(2, '0') : '—'
          }}<small>条有效确认</small><Lightning class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span>{{
            demo ? '示例突破确认' : trading ? '仅显示当日新鲜确认' : '非交易时段 · 不显示可执行买点'
          }}</span
          ><b>待验证规则</b></div
        ></article
      >
      <article class="metric-card green"
        ><div class="metric-label"><Umbrella />持仓风险提示<span>RISK GUARD</span></div
        ><div class="metric-value"
          >{{ demo || sellStatus ? sellData.length.toString().padStart(2, '0') : '—'
          }}<small>条当日风险</small><CircleCheck class="metric-watermark" /></div
        ><div class="metric-foot"
          ><span>覆盖 {{ demo ? 8 : (sellStatus?.holdings.length ?? '—') }} 只已标记持仓</span
          ><b>盘中 / 尾盘确认</b></div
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
            ><div class="engine-count">{{ engine.count ?? '—' }}<small>命中 / 标的</small></div
            ><TopRight class="engine-arrow" />
          </button>
          <button class="engine-settings" @click="go('settings')"
            ><Operation />配置我的指标与扫描规则<Right
          /></button>
        </section>
        <section class="terminal-panel sentiment-panel">
          <div class="panel-heading"
            ><h2><i></i>市场情绪温度</h2
            ><span>{{ normalizeDate(mood?.date) || 'WAITING' }}</span></div
          >
          <div class="mood-header"
            ><div
              ><span class="micro-label">MARKET SENTIMENT</span
              ><h3>{{ mood?.state || '等待情绪快照' }}</h3></div
            ><div class="mood-coef"
              >×{{ mood ? fmt(mood.coef, 2) : '—' }}<small>建议系数</small></div
            ></div
          >
          <div class="mood-spectrum"><i></i><i></i><i></i><i></i><i></i><i></i></div
          ><div class="spectrum-labels"><span>冰点 / 退潮</span><span>发酵 / 高潮</span></div>
          <div class="mood-factors"
            ><div
              ><span>涨停家数</span><b>{{ mood?.factors.n_zt ?? '—' }}<small>家</small></b></div
            ><div
              ><span>点火溢价</span><b class="rose-text">{{ pct(mood?.factors.premium) }}</b></div
            ><div
              ><span>市场宽度</span><b>{{ fmt(mood?.factors.ad) }}</b></div
            ><div
              ><span>最高连板</span
              ><b>{{ mood?.factors.max_streak ?? '—' }}<small>板</small></b></div
            ></div
          >
          <p class="panel-note">{{ mood?.reasons?.[0] || '等待引擎生成情绪因子与市场周期判断' }}</p>
        </section>
      </aside>

      <div class="screen-center">
        <section class="terminal-panel radar-panel">
          <div class="panel-heading"
            ><h2><i></i>全市场信号雷达</h2
            ><span class="live-label"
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
                >洗盘反包 · 涨停回调 · 强势续攻<br />{{ dataDate }} ·
                {{ marketSignals.length }} 条策略信号</p
              ><div class="radar-state"
                ><span class="status-light"></span
                >{{
                  demo
                    ? '演示雷达运行中'
                    : scanRunning
                      ? '正在扫描候选标的'
                      : trading
                        ? '交易时段 · 等待信号更新'
                        : '快照监测 · 等待交易时段'
                }}</div
              ><div class="radar-run-info"
                ><span
                  >最近扫描 <b>{{ timeOnly(scanData?.last_scan) }}</b></span
                ><span
                  >耗时 <b>{{ scanData ? fmt(scanData.last_duration, 1) + 's' : '—' }}</b></span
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
                >SIGNAL FIELD · {{ String(marketSignals.length).padStart(2, '0') }}</span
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
              ><i></i>策略候选池 <em>{{ filteredSignals.length }}</em></h2
            ><button class="panel-link" @click="go('opportunity')">查看全部 <TopRight /></button
          ></div>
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
                  ><th>标的 / 代码</th><th>命中策略</th><th>现价</th><th>涨跌幅</th><th>量比</th
                  ><th>状态</th></tr
                ></thead
              ><tbody
                ><tr
                  v-for="signal in filteredSignals"
                  :key="signalKey(signal)"
                  :class="{ selected: selected === signal }"
                  tabindex="0"
                  @click="selectedKey = signalKey(signal)"
                  @keydown.enter="selectedKey = signalKey(signal)"
                  ><td
                    ><strong>{{ signal.name }}</strong
                    ><small>{{ signal.code }} · {{ normalizeDate(signal.date) }}</small></td
                  ><td
                    ><span class="strategy-tag">{{ signal.strategy }}</span></td
                  ><td class="numeric">{{ fmt(signal.price) }}</td
                  ><td
                    class="numeric"
                    :class="signal.change_pct >= 0 ? 'rose-text' : 'green-text'"
                    >{{ pct(signal.change_pct) }}</td
                  ><td class="numeric">{{ fmt(signal.volume_ratio) }}</td
                  ><td
                    ><span
                      class="signal-tag"
                      :class="signal.stage === 'trigger' ? 'trigger' : 'watch'"
                      ><i></i
                      >{{
                        signal.stage_label || (signal.stage === 'trigger' ? '已触发' : '观察中')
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
                    : '暂无候选信号，等待指标命中'
              }}</p
              ><span>可启动扫描，或切换演示预览完整大屏</span></div
            ></div
          >
          <div class="candidate-footer"
            ><span><i class="status-light"></i>按引擎原始顺序展示 · 点击标的查看走势</span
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
            <article v-for="item in buyItems" :key="item.code" class="trade-alert buy-alert"
              ><div class="alert-top"
                ><span><TopRight />买入候选</span><time>{{ timeOnly(item.quote_time) }}</time></div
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
                  >防守价<b>{{ fmt(item.defense) }}</b></span
                ></div
              ><div class="alert-date"
                >{{ normalizeDate(intraData?.date) }} ·
                {{ demo ? '示例信号' : '规则待验证 · 仅候选提醒' }}</div
              ></article
            >
            <article
              v-for="item in sellData"
              :key="`${item.code}-${item.strategy}-${item.level}-${item.time}`"
              class="trade-alert sell-alert"
              ><div class="alert-top"
                ><span><BottomRight />卖出{{ item.level }}</span
                ><time>{{ timeOnly(item.time) }}</time></div
              ><div class="alert-stock"
                ><h3
                  >{{ item.name }}<small>{{ item.code }}</small></h3
                ><strong>{{ fmt(item.price) }}</strong></div
              ><p>{{ item.reasons.join(' · ') }}</p
              ><div class="alert-date"
                >{{ normalizeDate(item.date) || '日期未知' }} · {{ item.strategy }} ·
                {{ item.level === '确认' ? '确认信号' : '盘中预警' }}</div
              ></article
            >
            <div v-if="!buyItems.length && !sellData.length" class="screen-empty alert-empty"
              ><CircleCheck /><p>{{ trading ? '等待当日买卖信号' : '今日暂无有效买卖提示' }}</p
              ><span>{{
                intraData?.gate || intraData?.error || '买入看当日确认，卖出看持仓纪律'
              }}</span></div
            >
          </div>
          <button class="alert-bottom" @click="go('sell')">查看持仓纪律与关键价位 <Right /></button>
        </section>

        <section class="terminal-panel event-panel">
          <div class="panel-heading"
            ><h2><i></i>运行事件流</h2><span>EVENT LOG</span></div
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
              ><div
                v-for="notice in notices.slice(0, 3)"
                :key="notice.id"
                class="event-row notice-row"
                ><time>{{ normalizeDate(notice.time) }} {{ timeOnly(notice.time) }}</time
                ><span class="violet-text">NOTICE</span><p>{{ notice.title }}</p></div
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
            >{{ demo ? '示例走势' : '近 60 日日线' }} / <b class="cyan-text">收盘</b> /
            <b class="violet-text">MA20</b></span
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
              selected ? normalizeDate(selected.date) : '点击候选标的加载真实日线'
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
            ><span><Refresh />大屏刷新</span
            ><button :aria-pressed="autoRefresh" @click="autoRefresh = !autoRefresh"
              >{{ autoRefresh ? '30s 自动' : '已暂停'
              }}<i :class="{ enabled: autoRefresh }"></i></button></div
          ><div
            ><span><Compass />后台盯盘</span
            ><b>{{
              demo ? '演示运行中' : monitor?.running ? '运行中' : monitor ? '未开启' : '未连接'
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
      ></footer
    >
  </div>
</template>

<style scoped src="./screen.css"></style>
