<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh, Timer } from '@element-plus/icons-vue'
import { monitorApi, type SellSignal, type StockFlowItem } from '@/api/monitor'
import { screenApi } from '@/api/screen'
import { refreshDelay } from '../screen/signals'

defineOptions({ name: 'SellRiskControl' })

const signals = ref<SellSignal[]>([])
const status = ref<any>({})
const holdings = ref<any[]>([])
/** 按代码索引的主力资金画像（给卖出信号补"是谁在卖"的佐证） */
const flowMap = ref<Record<string, StockFlowItem>>({})
const plans = ref<any[]>([])
const rules = ref<any>({
  price_alert_enabled: true, price_warn_pct: 3, price_escalate_pct: 5,
  enabled: true, volume_surge_ratio: 5, ma20_buffer: 0.01,
  ma20_slope: -0.005, intraday_interval_minutes: 5, confirm_time: '14:50'
})
const saving = ref(false)
const scanning = ref(false)

const ruleText = computed(() =>
  `天量破位：量比≥${rules.value.volume_surge_ratio} 且阴线破前低/MA5；` +
  `20日线：斜率≤${rules.value.ma20_slope}、跌破>${(rules.value.ma20_buffer * 100).toFixed(1)}%且连续2日确认；` +
  `封涨停：前收低于MA20且MA20五日斜率≤${rules.value.ma20_slope}时提醒要跑`
)

const changeColor = (v: number) => v >= 0 ? '#c62828' : '#2e7d32'

let timer: ReturnType<typeof setTimeout>
let disposed = false
let requestId = 0
const syncFailed = ref(false)

// 自动同步只读取监控结果，不重置正在编辑的规则，也不触发扫描。
async function syncAlerts() {
  clearTimeout(timer)
  const id = ++requestId
  const started = Date.now()
  let delay = refreshDelay(null, 0)
  try {
    const [sigRes, statusRes, market] = await Promise.all([
      screenApi.sell(), screenApi.sellStatus(), screenApi.market().catch(() => null)
    ])
    if (disposed || id !== requestId) return
    delay = refreshDelay(market, Date.now() - started)
    const changed = sigRes.signals.some(s => !signals.value.some(row => row.code === s.code))
    signals.value = sigRes.signals
    status.value = statusRes
    syncFailed.value = false
    if (changed) void loadFlow()
  } catch {
    if (id === requestId) syncFailed.value = true
  } finally {
    if (!disposed && !document.hidden && id === requestId) timer = setTimeout(syncAlerts, delay)
  }
}

function onVisibilityChange() {
  if (document.hidden) clearTimeout(timer)
  else void syncAlerts()
}

async function loadData() {
  try {
    const [, holdRes, cfgRes, planRes] = await Promise.all([
      syncAlerts(), monitorApi.holdings(), monitorApi.getConfig(), monitorApi.positionsPlan().catch(() => null)
    ])
    holdings.value = holdRes?.rows || []
    plans.value = (planRes?.plans || []).filter((x: any) => x.success !== false)
    if (cfgRes?.sell) rules.value = { ...rules.value, ...cfgRes.sell }
  } catch { /* 请求层已提示 */ }
}

/** 给卖出信号批量补主力资金（1 次 filter 请求，失败不影响主流程） */
async function loadFlow() {
  const codes = Array.from(new Set(signals.value.map(s => s.code).filter(Boolean)))
  if (!codes.length) { flowMap.value = {}; return }
  try {
    const r = await monitorApi.stockFlow('codes', { codes })
    flowMap.value = Object.fromEntries((r.items || []).map(x => [x.code, x]))
  } catch { flowMap.value = {} }
}

const fmtYi = (v?: number | null) =>
  v === null || v === undefined ? '--' : `${v > 0 ? '+' : ''}${v.toFixed(2)}亿`

/** 主力净额（亿） */
const flowNet = (code: string) => {
  const f = flowMap.value[code]
  if (!f) return '--'
  // * 表示东财报表还停在上一交易日（盘前常见），结论只能当昨日参考
  return fmtYi(f.prime_net_yi) + (f.stale ? '*' : '')
}
const flowNetColor = (code: string) => {
  const f = flowMap.value[code]
  return f ? changeColor(f.prime_net_yi) : '#999'
}
/** 四象限短名（表格窄，放全称会换行） */
const QUAD_SHORT: Record<string, string> = {
  获利派发: '派发', 加仓推升: '加仓', 护盘吸筹: '护盘', 割肉出逃: '出逃',
  成本承接: '承接', 成本失守: '失守', 高位整理: '整理', 低位僵持: '僵持', 成本附近: '中性'
}
/** 现价相对主力 20 日成本：浮盈=主力有兑现空间，被套=主力在扛 */
const flowCost = (code: string) => {
  const f = flowMap.value[code]
  if (!f) return ''
  const q = QUAD_SHORT[f.quadrant] || ''
  const hasGap = f.cost20_gap !== null && f.cost20_gap !== undefined
  if (!hasGap) return q
  const gap = f.cost20_gap as number
  return `主力${gap > 0 ? '浮盈' : '被套'}${Math.abs(gap).toFixed(1)}%${q ? `·${q}` : ''}`
}
const flowCostColor = (code: string) => {
  const f = flowMap.value[code]
  if (!f) return '#999'
  if (f.cost20_gap !== null && f.cost20_gap !== undefined) return changeColor(f.cost20_gap)
  return f.action === 'sell_watch' ? '#2e7d32' : f.action === 'buy_watch' ? '#c62828' : '#999'
}

async function saveRules() {
  if (!(rules.value.price_escalate_pct > rules.value.price_warn_pct)) {
    ElMessage.warning('升级幅度必须大于预警幅度')
    return
  }
  saving.value = true
  try {
    await monitorApi.putConfig({ sell: rules.value })
    await loadData()
    ElMessage.success('卖出规则已保存并生效')
  } catch { /* 请求层已提示 */ } finally { saving.value = false }
}

async function scan(confirm = false) {
  scanning.value = true
  try {
    const res = await monitorApi.sellScan(confirm)
    if (res?.success === false) { ElMessage.warning(res.error || '扫描失败'); return }
    await loadData()
    ElMessage.info(res.new_count ? `新增 ${res.new_count} 条信号` : '本次无新增信号')
  } catch { /* 请求层已提示 */ } finally { scanning.value = false }
}

async function unreverse(code: string) {
  try {
    await monitorApi.holdingsRemove(code)
    await loadData()
    ElMessage.success('已取消持有标记')
  } catch { /* 请求层已提示 */ }
}

onMounted(() => {
  void loadData()
  document.addEventListener('visibilitychange', onVisibilityChange)
})
onUnmounted(() => {
  disposed = true
  clearTimeout(timer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div class="p-4">
    <ElCard shadow="never" class="mb-4">
      <template #header><span class="font-semibold">操作纪律卡（每只持仓的关键价位+四条纪律）</span></template>
      <div v-if="!plans.length" class="text-xs text-gray-400">
        暂无持仓纪律卡——在「标的池」登记持仓并填写成本后自动生成。
      </div>
      <div v-for="p in plans" :key="p.code" class="mb-3 pb-3 border-b border-gray-100 last:border-0">
        <div class="flex items-center justify-between flex-wrap gap-2 mb-1">
          <span class="font-semibold">{{ p.code }}
            <span class="text-xs text-gray-500 ml-2">成本 {{ p.cost }}｜最新收盘 {{ p.last_close }}｜浮动 {{ p.pnl_pct }}%</span>
          </span>
          <ElTag v-if="p.expiry" type="warning" size="small" effect="plain">验证期至 {{ p.expiry }}</ElTag>
        </div>
        <div class="text-xs text-gray-600 mb-1">
          生命线 <b>{{ p.levels.life_line }}</b>｜软止损 <b>{{ p.levels.soft_stop }}</b>｜硬止损 <b>{{ p.levels.hard_stop }}</b>
          ｜MA10 {{ p.levels.ma10 }}｜MA20 {{ p.levels.ma20 }}｜第一压力 <b class="text-red-600">{{ p.levels.resist }}</b>
        </div>
        <p v-if="status.structures?.[p.code]" class="text-xs text-gray-600 mb-1">
          <b>形态复核</b> {{ status.structures[p.code] }}
        </p>
        <ul class="text-xs text-gray-500 list-disc pl-4 m-0">
          <li v-for="(rl, i) in p.rules" :key="i">{{ rl }}</li>
        </ul>
      </div>
      <p class="text-xs text-gray-400 m-0">近20日有封板时，生命线和止损价取最近涨停日高低价中点。无封板时，软止损取MA10，硬止损取生命线。第一压力为20日高点。</p>
    </ElCard>

    <ElCard shadow="never" class="mb-4">
      <div class="flex items-center justify-between flex-wrap gap-3">
        <div>
          <div class="flex items-center gap-2">
            <span class="text-lg font-semibold">持仓风控 · 卖出提醒</span>
            <ElTag type="danger" size="small" effect="dark">仅标记持有后生效</ElTag>
          </div>
          <p class="text-sm text-gray-500 mt-2">
            <template v-if="status.enabled && status.rules?.price_alert_enabled">每分钟检查持仓报价，</template>
            每 {{ status.rules?.intraday_interval_minutes || 5 }} 分钟检查量价和均线，
            {{ status.rules?.confirm_time || '14:50' }} 尾盘确认。
            <template v-if="status.times?.[2]">
              {{ status.times[2] }} 按实时价复核，昨收守住而现价跌破涨停日高低价中点时连续提醒 {{ status.rules.notify_times }} 次。
            </template>
          </p>
          <p v-if="syncFailed" class="text-sm text-red-600">提醒同步失败，当前显示上次结果</p>
          <p v-else-if="status.enabled && status.last_price_check" class="text-xs text-gray-500">
            最近自动检查 {{ status.last_price_check.slice(0, 19).replace('T', ' ') }}
            <span v-if="status.missing_quotes?.length" class="text-red-600"> · 缺少有效报价 {{ status.missing_quotes.join('、') }}</span>
          </p>
        </div>
        <div class="flex gap-2 flex-wrap">
          <ElButton :icon="Refresh" :loading="scanning" @click="scan(false)">扫描预警</ElButton>
          <ElButton :loading="scanning" @click="scan(true)">尾盘确认</ElButton>
        </div>
      </div>
    </ElCard>

    <ElRow :gutter="12" class="mb-4">
      <ElCol :span="8">
        <ElCard shadow="never">
          <div class="text-sm text-gray-500">规则开关</div>
          <div class="text-lg font-semibold mt-1" :style="{ color: status.enabled ? '#c62828' : '#909399' }">
            {{ status.enabled ? '已开启' : '已关闭' }}
          </div>
        </ElCard>
      </ElCol>
      <ElCol :span="8">
        <ElCard shadow="never">
          <div class="text-sm text-gray-500">持有股票</div>
          <div class="text-lg font-semibold mt-1">{{ holdings.length }} 只</div>
        </ElCard>
      </ElCol>
      <ElCol :span="8">
        <ElCard shadow="never">
          <div class="text-sm text-gray-500">累计信号</div>
          <div class="text-lg font-semibold mt-1">{{ status.signal_count || 0 }} 条</div>
        </ElCard>
      </ElCol>
    </ElRow>

    <ElCard shadow="never" class="mb-4">
      <template #header><span class="font-semibold">规则参数</span></template>
      <ElForm label-position="top" size="small">
        <ElRow :gutter="12">
          <ElCol :span="6">
            <ElFormItem label="启用卖出提醒">
              <ElSwitch v-model="rules.enabled" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="6">
            <ElFormItem label="天量量比阈值">
              <ElInputNumber v-model="rules.volume_surge_ratio" :min="1" :max="20" :step="0.5" style="width:100%" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="6">
            <ElFormItem label="MA20跌破缓冲">
              <ElInputNumber v-model="rules.ma20_buffer" :min="0" :max="0.1" :step="0.005" style="width:100%" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="6">
            <ElFormItem label="MA20斜率门槛">
              <ElInputNumber v-model="rules.ma20_slope" :min="-0.05" :max="0.05" :step="0.005" style="width:100%" />
            </ElFormItem>
          </ElCol>
        </ElRow>
        <ElRow :gutter="12">
          <ElCol :span="8">
            <ElFormItem label="每分钟价格预警">
              <ElSwitch v-model="rules.price_alert_enabled" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="8">
            <ElFormItem label="预警幅度 (%)">
              <ElInputNumber v-model="rules.price_warn_pct" :min="0.5" :max="20" :step="0.5" style="width:100%" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="8">
            <ElFormItem label="升级幅度 (%)">
              <ElInputNumber v-model="rules.price_escalate_pct" :min="1" :max="30" :step="0.5" style="width:100%" />
            </ElFormItem>
          </ElCol>
        </ElRow>
        <p class="text-xs text-gray-500 mb-3">
          分别跟踪较昨收的跌幅和从日内高点的回落幅度。冲高回落要求日内最高涨幅先达到预警幅度。
          同一股票每种风险每档每天提醒一次，跳档只报最高档。关闭后保留原有急跌和均线规则。
        </p>
        <ElRow :gutter="12">
          <ElCol :span="6">
            <ElFormItem label="完整扫描间隔(分)">
              <ElInputNumber v-model="rules.intraday_interval_minutes" :min="1" :max="30" style="width:100%" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="6">
            <ElFormItem label="尾盘确认时点">
              <ElInput v-model="rules.confirm_time" placeholder="14:50" />
            </ElFormItem>
          </ElCol>
          <ElCol :span="12" class="flex items-end">
            <ElButton type="primary" :loading="saving" @click="saveRules">保存规则</ElButton>
          </ElCol>
        </ElRow>
      </ElForm>
      <p class="text-xs text-gray-400 mt-1">{{ ruleText }}</p>
    </ElCard>

    <ElCard shadow="never" class="mb-4">
      <template #header><span class="font-semibold">已标记持有</span></template>
      <div v-if="!holdings.length" class="text-sm text-gray-400 py-3">
        暂无持有股票。请在「标的池」页面点击「标记持有」，只有被标记的股票才会触发卖出提醒。
      </div>
      <div v-else class="flex flex-wrap gap-2">
        <ElTag v-for="h in holdings" :key="h.code" type="danger" effect="plain" closable @close="unreverse(h.code)">
          {{ h.name }}（{{ h.code }}）{{ h.change_pct == null ? '' : (h.change_pct >= 0 ? '+' : '') + h.change_pct.toFixed(2) + '%' }}
        </ElTag>
      </div>
    </ElCard>

    <ElCard shadow="never">
      <template #header>
        <div class="flex items-center justify-between">
          <span class="font-semibold">持仓提醒（{{ signals.length }}）</span>
          <span class="text-xs text-gray-400 flex items-center gap-1"><Timer class="w-4 h-4" />高位缩量上涨仅观察，后续两个交易日复查</span>
        </div>
      </template>
      <ElTable :data="signals" stripe size="small" empty-text="暂无持仓提醒">
        <ElTableColumn label="级别" width="85">
          <template #default="{ row }">
            <ElTag :type="row.level === '观察' ? 'info' : row.level === '确认' || row.price_stage >= 2 ? 'danger' : 'warning'" size="small" effect="dark">
              {{ row.price_stage >= 2 ? '风险升级' : row.level }}
            </ElTag>
          </template>
        </ElTableColumn>
        <ElTableColumn label="时间" width="110">
          <template #default="{ row }">{{ row.date }} {{ row.time }}</template>
        </ElTableColumn>
        <ElTableColumn label="股票" min-width="150">
          <template #default="{ row }">{{ row.name }}（{{ row.code }}）</template>
        </ElTableColumn>
        <ElTableColumn label="信号" width="130" prop="strategy" />
        <ElTableColumn label="现价" width="85" align="right" prop="price" />
        <ElTableColumn label="涨跌幅" width="90" align="right">
          <template #default="{ row }"><span :style="{ color: changeColor(row.change_pct) }">{{ row.change_pct }}%</span></template>
        </ElTableColumn>
        <ElTableColumn label="量比" width="75" align="right" prop="volume_ratio" />
        <ElTableColumn label="主力资金" width="140" align="right">
          <template #header>
            <ElTooltip
              content="主力净额（超大单净+大单净）＋现价相对主力20日成本；带 * 表示东财报表尚未更新到当日，只能当昨日参考"
              placement="top"
            >
              <span class="cursor-help border-b border-dashed border-gray-400">主力资金</span>
            </ElTooltip>
          </template>
          <template #default="{ row }">
            <div :style="{ color: flowNetColor(row.code) }">{{ flowNet(row.code) }}</div>
            <div v-if="flowCost(row.code)" class="text-xs" :style="{ color: flowCostColor(row.code) }">
              {{ flowCost(row.code) }}
            </div>
          </template>
        </ElTableColumn>
        <ElTableColumn label="触发依据" min-width="240">
          <template #default="{ row }"><span class="text-xs">{{ (row.reasons || []).join(' · ') }}</span></template>
        </ElTableColumn>
      </ElTable>
      <p class="text-xs text-gray-400 mt-3">
        形态复核使用此前交易日的高点和支撑，盘中暂越需等收盘确认。形态仅供参考，不改变卖出纪律，系统不做自动交易。
        <br />
        「主力资金」为东财真实大单口径（超大单净＋大单净），「主力浮盈/被套」＝现价相对主力 20 日成本。
        同一个流出方向，主力浮盈时是<b>兑现</b>、被套时是<b>割肉</b>，含义完全不同 ——
        这是佐证维度，不构成买卖点。
      </p>
    </ElCard>
  </div>
</template>
