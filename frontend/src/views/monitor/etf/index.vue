<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox, type TabPaneName } from 'element-plus'
import { monitorApi } from '@/api/monitor'
import type {
  EtfAuctionItem,
  EtfFundItem,
  EtfPoolItem,
  EtfScanItem,
  EtfScanSignal,
  EtfSearchItem,
  EtfSignal
} from '@/api/monitor'

defineOptions({ name: 'EtfMonitor' })

const pool = ref<EtfPoolItem[]>([])
const signals = ref<EtfSignal[]>([])
const scanItems = ref<EtfScanItem[]>([])
const scanSignals = ref<EtfScanSignal[]>([])
const scanDate = ref('--')
const loading = ref(false)
const scanning = ref(false)
const searchQ = ref('')
const searchResults = ref<EtfSearchItem[]>([])
const searching = ref(false)
const hotlist = ref<{ pct: EtfSearchItem[]; volume: EtfSearchItem[]; n: number } | null>(null)
const activeTab = ref('pool')
// 资金监控
const fundScope = ref<'pool' | 'global'>('pool')
const fundItems = ref<EtfFundItem[]>([])
const fundLoading = ref(false)
const fundTime = ref('')
/** 本批数据口径（降级到腾讯代理时必须让用户看见，否则会误信分数） */
const fundSource = ref<'sina' | 'eastmoney' | 'tencent_proxy' | 'mixed' | 'none' | ''>('')
const fundDegraded = ref(false)
const auction = ref<EtfAuctionItem[]>([])
const auctionNote = ref('')
// 收盘预确认（14:45 自动推送；此处只预览不发邮件）
const preRows = ref<Array<{ kind: 'buy' | 'sell' | 'near'; code: string; name: string; price: number; line: string }>>([])
const preNote = ref('')
const preLoading = ref(false)

const loadData = async () => {
  loading.value = true
  try {
    const [st, sigs] = await Promise.all([
      monitorApi.etfStatus(),
      monitorApi.etfSignals(50)
    ])
    pool.value = st.pool || []
    signals.value = sigs.items || []
    scanItems.value = (st.last_scan?.items || []) as EtfScanItem[]
    scanSignals.value = (st.last_scan?.signals || []) as EtfScanSignal[]
    scanDate.value = st.last_scan?.date || '--'
  } finally {
    loading.value = false
  }
}

const runScan = async () => {
  scanning.value = true
  try {
    await monitorApi.etfScan()
    ElMessage.success('扫描完成（信号收盘确认、次日执行）')
    await loadData()
  } finally {
    scanning.value = false
  }
}

const runRefresh = async () => {
  scanning.value = true
  try {
    await monitorApi.etfRefresh()
    ElMessage.success('K线缓存已刷新')
    await loadData()
  } finally {
    scanning.value = false
  }
}

const doSearch = async () => {
  if (!searchQ.value.trim()) return
  searching.value = true
  try {
    const r = await monitorApi.etfSearch(searchQ.value.trim())
    searchResults.value = r.items || []
  } finally {
    searching.value = false
  }
}

const addToPool = async (row: EtfSearchItem) => {
  const r: any = await monitorApi.etfPoolAdd(row.code, row.name)
  if (r && r.success === false) ElMessage.info(`${row.name || row.code} 已在池内，无需重复添加`)
  else ElMessage.success(`${row.name || row.code} 已加入池子`)
  await loadData()
}

/** 询问买入成本。返回：undefined=取消（中止操作）；null=留空（只标记不记成本）；>0=成本 */
const askCost = async (title: string): Promise<number | null | undefined> => {
  try {
    const { value } = await ElMessageBox.prompt(
      '输入买入成本价（留空则只标记持仓、不记成本）', title,
      { inputPattern: /^\d*\.?\d*$/, inputErrorMessage: '成本必须是数字', inputValue: '' }
    )
    const v = parseFloat(value)
    return Number.isFinite(v) && v > 0 ? v : null
  } catch { return undefined } // 取消
}

/** 搜索结果一步到位：入池 + 标记持仓（可选成本） */
const addAndHold = async (row: EtfSearchItem) => {
  const cost = await askCost(`标记 ${row.name || row.code} 持仓`)
  if (cost === undefined) return
  const r: any = await monitorApi.etfPoolAdd(row.code, row.name)
  await monitorApi.etfHoldingsToggle(row.code, cost)
  ElMessage.success(`${row.name || row.code} 已入池并标记持仓${cost ? `（成本 ${cost}）` : ''}${r?.success === false ? '，原本已在池内' : ''}`)
  await loadData()
}

const toggleHold = async (row: EtfPoolItem) => {
  if (row.in_position) {
    await monitorApi.etfHoldingsToggle(row.code)
    ElMessage.success(`${row.name} 已取消持仓标记`)
  } else {
    const cost = await askCost(`标记 ${row.name} 持仓`)
    if (cost === undefined) return
    await monitorApi.etfHoldingsToggle(row.code, cost)
    ElMessage.success(`${row.name} 已标记持仓${cost ? `（成本 ${cost}）` : ''}——跌破中轨将盘中预警`)
  }
  await loadData()
}

/** 点击成本列修改（仅持仓标记的 ETF） */
const editCost = async (row: EtfPoolItem) => {
  if (!row.in_position) { ElMessage.info('只有标记持仓的 ETF 才有买入成本'); return }
  try {
    const { value } = await ElMessageBox.prompt('输入新的买入成本价', `修改 ${row.name} 成本`,
      { inputValue: row.entry_price != null ? String(row.entry_price) : '',
        inputPattern: /^\d*\.?\d*$/, inputErrorMessage: '成本必须是数字' })
    const v = parseFloat(value)
    if (!Number.isFinite(v) || v <= 0) { ElMessage.warning('已取消：成本需大于 0'); return }
    await monitorApi.etfHoldingsCost(row.code, v)
    ElMessage.success(`${row.name} 成本已更新为 ${v}`)
    await loadData()
  } catch { /* 取消 */ }
}

const removeFromPool = async (row: EtfPoolItem) => {
  await ElMessageBox.confirm(`确认把 ${row.name || row.code} 移出监控池？`, '提示', { type: 'warning' })
  await monitorApi.etfPoolRemove(row.code)
  ElMessage.success('已移出')
  await loadData()
}

const loadHotlist = async () => {
  hotlist.value = await monitorApi.etfHotlist(15)
}

/** 资金监控（池内/全市场） */
/** 数据口径徽标文案：代理口径是降级路径，必须显式标出 */
const fundSourceLabel = computed(() => {
  switch (fundSource.value) {
    case 'sina':
      return '新浪四档大单'
    case 'eastmoney':
      return '东财大单'
    case 'tencent_proxy':
      return '腾讯代理·降级'
    case 'mixed':
      return '混口径'
    case 'none':
      return '无资金流数据'
    default:
      return ''
  }
})

const loadFund = async () => {
  fundLoading.value = true
  try {
    const r = await monitorApi.etfFund(fundScope.value, 20)
    fundItems.value = r.items || []
    fundTime.value = (r.time || '').replace('T', ' ').slice(5, 16)
    fundSource.value = r.source || ''
    fundDegraded.value = !!r.degraded
  } finally {
    fundLoading.value = false
  }
}

/** 竞价资金快照（9:15–9:35 之外返回最近一次） */
const loadAuction = async () => {
  try {
    const r = await monitorApi.etfAuction()
    auction.value = r.items || []
    auctionNote.value = r.window_ok ? `竞价窗口内实时（${(r.time || '').slice(11, 16)}）` : (r.note || '')
  } catch {
    auction.value = []
  }
}

/** 收盘预确认（只预告 14:45 时点会确认什么，不产生买卖点） */
const loadPreconfirm = async () => {
  preLoading.value = true
  try {
    const r = await monitorApi.etfPreconfirm()
    if (!r.success) {
      preRows.value = []
      preNote.value = r.error || '未启用'
      return
    }
    preRows.value = [
      ...(r.buy || []).map(([code, name, price, up]) => ({
        kind: 'buy' as const, code, name, price, line: `上轨 ${Number(up).toFixed(3)}`
      })),
      ...(r.sell || []).map(([code, name, price, mid]) => ({
        kind: 'sell' as const, code, name, price, line: `中轨 ${Number(mid).toFixed(3)}`
      })),
      ...(r.near || []).map(([code, name, price, mid, up]) => ({
        kind: 'near' as const, code, name, price,
        line: `中轨 ${Number(mid).toFixed(3)} / 上轨 ${Number(up).toFixed(3)}`
      }))
    ]
    preNote.value = `数据日 ${r.date}`
  } catch (e: any) {
    preRows.value = []
    preNote.value = e?.message || '读取失败'
  } finally {
    preLoading.value = false
  }
}

const fundAdd = async (row: EtfFundItem) => {  await monitorApi.etfPoolAdd(row.code, row.name)
  ElMessage.success(`${row.name} 已加入池子`)
  await loadData()
}

/** 建议 → 标签颜色（A 股习惯：红=偏多，绿=偏空） */
const actTag = (a?: string): 'danger' | 'success' | 'info' =>
  a === 'buy_watch' ? 'danger' : a === 'sell_watch' ? 'success' : 'info'
const actLabel = (a?: string) =>
  ({ buy_watch: '可关注', sell_watch: '减仓关注', hold: '—' })[a || 'hold'] || '—'
const scoreType = (v: number): 'danger' | 'warning' | 'success' | 'info' =>
  v >= 72 ? 'danger' : v >= 60 ? 'warning' : v <= 32 ? 'success' : 'info'
const advTag = (a?: string): 'danger' | 'success' | 'warning' | 'info' =>
  a === 'buy' ? 'danger' : a === 'sell' ? 'success' : a === 'watch' ? 'warning' : 'info'
const advLabel = (a?: string) =>
  ({ buy: '可布局', sell: '减仓', watch: '观察', hold: '中性', avoid: '回避' })[a || 'hold'] || '—'

const onTabChange = (tab: TabPaneName) => {
  if (tab === 'hot') loadHotlist()
}

const inPosCount = computed(() => pool.value.filter((p) => p.in_position).length)

/** 最近一次扫描中，各 ETF 命中的战法（含 watch 级） */
const hitsByCode = computed<Record<string, string[]>>(() => {
  const m: Record<string, string[]> = {}
  for (const s of scanSignals.value) {
    (m[s.code] = m[s.code] || []).push(s.stage_label)
  }
  return m
})
const lastScanTitle = computed(() => {
  const ls = (pool.value.length, signals.value[0])
  return ls ? `${ls.tdate}` : '--'
})

const retColor = (v?: number | null) =>
  v === null || v === undefined ? '#999' : v >= 0 ? '#c62828' : '#2e7d32'
const fmtRet = (v?: number | null) =>
  v === null || v === undefined ? '--' : `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
const outTag = (o?: string) =>
  ({ resolved: 'success', pending: 'warning', no_data: 'info' } as const)[o || 'pending'] || 'info'
const outLabel = (o?: string) =>
  ({ resolved: '已验证', pending: '待验证', no_data: '无数据' })[o || 'pending'] || '--'

onMounted(() => {
  loadData()
  loadFund()
  loadAuction()
  loadPreconfirm()
})
</script>

<template>
  <div class="p-4 flex flex-col gap-4">
    <el-card shadow="never">
      <div class="flex items-center justify-between flex-wrap gap-2">
        <div class="flex items-center gap-2">
          <span class="text-lg font-bold">ETF 监控</span>
          <el-tag type="success" size="small">S4 波动收缩突破（回测唯一稳健）</el-tag>
          <el-tag type="info" size="small">T+1 · 收盘确认 · 次日执行</el-tag>
        </div>
        <div class="flex gap-2">
          <el-button type="primary" :loading="scanning" @click="runScan">立即扫描</el-button>
          <el-button :loading="scanning" @click="runRefresh">刷新缓存</el-button>
        </div>
      </div>
    </el-card>

    <!-- 池子 -->
    <el-card shadow="never">
      <template #header>
        <div class="flex items-center justify-between">
          <span class="font-bold">
            监控池（{{ pool.length }} 只 · 纸面持仓 {{ inPosCount }}）
            <el-tag size="small" type="info" class="ml-2">最近信号 {{ lastScanTitle }}</el-tag>
          </span>
        </div>
      </template>
      <el-table :data="pool" size="small" stripe :loading="loading">
        <el-table-column prop="code" label="代码" width="90" />
        <el-table-column prop="name" label="名称" min-width="130" />
        <el-table-column label="现价" width="90" align="center">
          <template #default="{ row }">{{ row.price ?? '--' }}</template>
        </el-table-column>
        <el-table-column prop="date" label="数据日期" width="110" align="center" />
        <el-table-column label="纸面持仓" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="row.in_position ? 'danger' : 'info'" size="small">
              {{ row.in_position ? '持有' : '空仓' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="成本" width="90" align="center">
          <template #default="{ row }">
            <span v-if="row.in_position" class="cost-edit" title="点击修改成本"
                  @click="editCost(row as EtfPoolItem)">{{ row.entry_price ?? '未记' }}</span>
            <span v-else>--</span>
          </template>
        </el-table-column>
        <el-table-column label="浮盈" width="90" align="center">
          <template #default="{ row }">
            <span :style="{ color: retColor(row.pnl_pct) }">{{ fmtRet(row.pnl_pct) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="生命线(中轨)" width="110" align="center">
          <template #default="{ row }">{{ row.life_line ?? '--' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="110" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.flags?.freeze" type="warning" size="small">❄️冰点</el-tag>
            <el-tag v-else-if="row.flags?.squeeze" type="primary" size="small">收缩中</el-tag>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="战法命中" min-width="150">
          <template #default="{ row }">
            <template v-if="(hitsByCode[row.code] || []).length">
              <el-tag v-for="t in (hitsByCode[row.code] || []).slice(0, 3)" :key="t" size="small"
                      :type="t.includes('买入') || t.includes('翻多') ? 'danger' : t.includes('冰点') ? 'warning' : 'info'"
                      class="mr-1">{{ t }}</el-tag>
            </template>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="140" align="center">
          <template #default="{ row }">
            <el-button link :type="row.in_position ? 'warning' : 'success'" size="small"
                       @click="toggleHold(row as EtfPoolItem)">
              {{ row.in_position ? '取消持有' : '标记持有' }}
            </el-button>
            <el-button link type="danger" size="small" @click="removeFromPool(row as EtfPoolItem)">移出</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 资金监控：有资金进入→可关注；拉高派发/折价出货→减仓关注 -->
    <el-card shadow="never">
      <template #header>
        <div class="flex items-center justify-between flex-wrap gap-2">
          <span class="font-bold">
            资金监控
            <el-tag size="small" type="info" class="ml-2">60 秒轮询</el-tag>
            <el-tag v-if="fundSourceLabel" size="small" :type="fundDegraded ? 'warning' : 'success'" class="ml-1">
              {{ fundSourceLabel }}
            </el-tag>
            <span class="text-xs text-gray-400 ml-2">
              主动买占比 · 折溢价 · 量比 · 主力净额｜资金分 = 加权合成
            </span>
          </span>
          <div class="flex items-center gap-2">
            <el-radio-group v-model="fundScope" size="small" @change="loadFund">
              <el-radio-button value="pool">池内</el-radio-button>
              <el-radio-button value="global">全市场</el-radio-button>
            </el-radio-group>
            <el-button size="small" :loading="fundLoading" @click="loadFund">刷新</el-button>
            <span class="text-xs text-gray-400">{{ fundTime }}</span>
          </div>
        </div>
      </template>
      <div v-if="!fundItems.length" class="text-gray-400 text-sm">
        暂无资金数据——交易时段每 60 秒自动扫描；盘后显示最近一次收盘快照
      </div>
      <el-table v-else :data="fundItems" size="small" stripe :loading="fundLoading">
        <el-table-column label="标的" min-width="150">
          <template #default="{ row }">
            <span class="font-medium">{{ row.name }}</span>
            <span class="text-gray-400 text-xs ml-1">{{ row.code }}</span>
            <el-tag v-if="row.in_position" type="danger" size="small" class="ml-1">持</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="现价" width="80" align="center">
          <template #default="{ row }">{{ row.price }}</template>
        </el-table-column>
        <el-table-column label="涨跌" width="80" align="center">
          <template #default="{ row }">
            <span :style="{ color: retColor(row.pct) }">{{ fmtRet(row.pct) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="资金分" width="112" align="center">
          <template #default="{ row }">
            <el-tag :type="scoreType(row.score)" size="small">{{ row.score }}</el-tag>
            <span class="text-xs text-gray-400 ml-1 whitespace-nowrap">{{ row.grade_label }}</span>
          </template>
        </el-table-column>
        <el-table-column label="主力净额" width="100" align="center">
          <template #default="{ row }">
            <div v-if="row.net_in_yi !== null && row.net_in_yi !== undefined"
                 :style="{ color: retColor(row.net_in_yi) }">
              {{ row.net_in_yi > 0 ? '+' : '' }}{{ row.net_in_yi.toFixed(2) }}亿
            </div>
            <div v-else class="text-gray-400">--</div>
            <div v-if="row.net_ratio !== null && row.net_ratio !== undefined"
                 class="text-xs" :style="{ color: retColor(row.net_ratio) }">
              占{{ row.net_ratio > 0 ? '+' : '' }}{{ row.net_ratio }}%
            </div>
          </template>
        </el-table-column>
        <el-table-column label="超大单" width="88" align="center">
          <template #default="{ row }">
            <span v-if="row.super_net_yi !== null && row.super_net_yi !== undefined"
                  :style="{ color: retColor(row.super_net_yi) }">
              {{ row.super_net_yi > 0 ? '+' : '' }}{{ row.super_net_yi.toFixed(2) }}
            </span>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="大单" width="88" align="center">
          <template #default="{ row }">
            <span v-if="row.big_net_yi !== null && row.big_net_yi !== undefined"
                  :style="{ color: retColor(row.big_net_yi) }">
              {{ row.big_net_yi > 0 ? '+' : '' }}{{ row.big_net_yi.toFixed(2) }}
            </span>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="溢价" width="78" align="center">
          <template #default="{ row }">
            <span v-if="row.premium !== null && row.premium !== undefined"
                  :style="{ color: row.premium >= 0 ? '#c62828' : '#2e7d32' }">
              {{ row.premium > 0 ? '+' : '' }}{{ row.premium.toFixed(2) }}%
            </span>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="量比" width="70" align="center">
          <template #default="{ row }">{{ row.vr ?? '--' }}</template>
        </el-table-column>
        <el-table-column label="信号" min-width="190">
          <template #default="{ row }">
            <el-tag :type="actTag(row.action)" size="small" class="mr-1">{{ actLabel(row.action) }}</el-tag>
            <el-tag v-for="t in row.tags" :key="t" size="small" type="info" class="mr-1">{{ t }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column v-if="fundScope === 'global'" label="操作" width="80" align="center">
          <template #default="{ row }">
            <el-button link type="primary" size="small" @click="fundAdd(row as EtfFundItem)">加池</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="text-xs text-gray-400 mt-2 leading-relaxed">
        口径：主力净额＝<b>新浪四档大单口径</b>（超大单净＋大单净），净占比＝主力净额/成交额；
        该源不可用时降级为东财 f62，再降级为腾讯「主动买−主动卖」代理——代理不区分单笔大小、
        封板时会反号（实测 512480 涨停日 代理 −0.22 亿 vs 真实 +2.78 亿），故代理口径不下「派发/吸筹」结论。
        溢价＝场内价/IOPV−1，|溢价|&gt;3% 视为净值未更新、不参与评分。
        <b>封板标的只看次日竞价承接，不在板上追。</b>
      </div>
    </el-card>

    <!-- 竞价资金（9:26 快照，收盘后回看当天竞价） -->
    <el-card shadow="never">
      <template #header>
        <div class="flex items-center justify-between flex-wrap gap-2">
          <span class="font-bold">
            竞价资金
            <el-tag size="small" type="info" class="ml-2">9:26 自动推送</el-tag>
            <span class="text-xs text-gray-400 ml-2">竞价量占昨量 · 高开幅度 · 折溢价</span>
          </span>
          <el-button size="small" @click="loadAuction">读取快照</el-button>
        </div>
      </template>
      <div v-if="auctionNote" class="text-xs text-amber-600 mb-2">{{ auctionNote }}</div>
      <div v-if="!auction.length" class="text-gray-400 text-sm">
        暂无竞价快照——每日 9:26 自动生成并推送（ETF 为 T+1，竞价高开不等于当日买点）
      </div>
      <el-table v-else :data="auction" size="small" stripe>
        <el-table-column label="标的" min-width="150">
          <template #default="{ row }">
            <span class="font-medium">{{ row.name }}</span>
            <span class="text-gray-400 text-xs ml-1">{{ row.code }}</span>
            <el-tag v-if="row.in_position" type="danger" size="small" class="ml-1">持</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="竞价涨幅" width="90" align="center">
          <template #default="{ row }">
            <span :style="{ color: retColor(row.gap) }">{{ fmtRet(row.gap) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="竞价量" width="110" align="center">
          <template #default="{ row }">{{ row.auc_vol_wan }} 万份</template>
        </el-table-column>
        <el-table-column label="占昨量" width="86" align="center">
          <template #default="{ row }">
            <span v-if="row.share_ratio !== null">{{ row.share_ratio }}%</span>
            <span v-else class="text-gray-400">--</span>
          </template>
        </el-table-column>
        <el-table-column label="分层" width="120" align="center">
          <template #default="{ row }">
            <el-tag :type="advTag(row.advice)" size="small">{{ row.layer }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="建议" width="84" align="center">
          <template #default="{ row }">
            <el-tag :type="advTag(row.advice)" size="small" effect="plain">{{ advLabel(row.advice) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="说明" min-width="260">
          <template #default="{ row }">
            <span class="text-xs text-gray-500">{{ row.note }}</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 收盘预确认（14:45 自动推送，只预告不执行） -->
    <el-card shadow="never">
      <template #header>
        <div class="flex items-center justify-between flex-wrap gap-2">
          <span class="font-bold">
            收盘预确认
            <el-tag size="small" type="info" class="ml-2">14:45 自动推送</el-tag>
            <span class="text-xs text-gray-400 ml-2">预告今晚将确认什么，不产生买卖点</span>
          </span>
          <el-button size="small" :loading="preLoading" @click="loadPreconfirm">预览</el-button>
        </div>
      </template>
      <div v-if="preNote" class="text-xs text-amber-600 mb-2">{{ preNote }}</div>
      <div v-if="!preRows.length" class="text-gray-400 text-sm">
        暂无预确认——每日 14:45 自动生成；只有现价触及上轨/跌破中轨，或距线 ±0.5% 时才有内容
      </div>
      <el-table v-else :data="preRows" size="small" stripe>
        <el-table-column label="类型" width="100" align="center">
          <template #default="{ row }">
            <el-tag :type="row.kind === 'buy' ? 'danger' : row.kind === 'sell' ? 'warning' : 'info'" size="small">
              {{ row.kind === 'buy' ? '买入候选' : row.kind === 'sell' ? '卖出复核' : '临界观察' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="标的" min-width="170">
          <template #default="{ row }">
            <span class="font-medium">{{ row.name }}</span>
            <span class="text-gray-400 text-xs ml-1">{{ row.code }}</span>
          </template>
        </el-table-column>
        <el-table-column label="现价" width="90" align="right">
          <template #default="{ row }">{{ Number(row.price).toFixed(3) }}</template>
        </el-table-column>
        <el-table-column label="触发线" min-width="200">
          <template #default="{ row }"><span class="text-xs text-gray-500">{{ row.line }}</span></template>
        </el-table-column>
      </el-table>
      <div class="text-xs text-gray-400 mt-2">
        买入候选＝若收盘守住上轨，今晚确认买入（明日执行）；卖出复核＝若收盘不收回中轨，今晚确认卖出。
        <b>一律以 15:20 收盘复核为准，试错档日仓位按 1/4 执行。</b>
      </div>
    </el-card>

    <!-- 今日扫描（含 watch 级：冰点/收缩观察，不进验证闭环） -->
    <el-card shadow="never">
      <template #header>
        <span class="font-bold">今日扫描（{{ scanDate }} · 站内+邮件同步推送）</span>
      </template>
      <div v-if="!scanItems.length" class="text-gray-400 text-sm">暂无扫描记录——每日 15:20 自动扫描，或点右上角「立即扫描」</div>
      <template v-else>
        <div class="flex flex-wrap gap-2 mb-3">
          <el-tag v-for="it in scanItems" :key="it.code" size="small"
                  :type="it.flags?.freeze ? 'warning' : it.flags?.squeeze ? 'primary' : 'info'">
            {{ it.name }} {{ it.chg >= 0 ? '+' : '' }}{{ it.chg.toFixed(1) }}%
            {{ it.flags?.freeze ? '❄️冰点' : it.flags?.squeeze ? '收缩中' : '' }}
          </el-tag>
        </div>
        <el-table v-if="scanSignals.length" :data="scanSignals" size="small" stripe>
          <el-table-column prop="stage_label" label="级别" width="110" align="center">
            <template #default="{ row }">
              <el-tag :type="row.stage === 'trigger' ? 'danger' : 'warning'" size="small">{{ row.stage_label }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="标的" min-width="140">
            <template #default="{ row }">{{ row.name }}<span class="text-gray-400">({{ row.code }})</span></template>
          </el-table-column>
          <el-table-column prop="price" label="信号价" width="90" align="center" />
          <el-table-column label="理由" min-width="260">
            <template #default="{ row }">
              <span class="text-xs text-gray-500">{{ (row.reasons || []).join('；') }}</span>
            </template>
          </el-table-column>
        </el-table>
        <div v-else class="text-gray-400 text-sm">今日无买卖/观察信号</div>
      </template>
    </el-card>

    <el-tabs v-model="activeTab" @tab-change="onTabChange">
      <!-- 信号 -->
      <el-tab-pane label="信号与验证" name="signals">
        <el-card shadow="never">
          <el-table :data="signals" size="small" stripe>
            <el-table-column prop="tdate" label="信号日" width="100" />
            <el-table-column label="标的" min-width="140">
              <template #default="{ row }">{{ row.name }}<span class="text-gray-400">({{ row.code }})</span></template>
            </el-table-column>
            <el-table-column label="方向" width="90" align="center">
              <template #default="{ row }">
                <el-tag :type="row.direction === 'down' ? 'warning' : 'danger'" size="small">
                  {{ row.direction === 'down' ? '卖出' : '买入' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="信号价" width="90" align="center">
              <template #default="{ row }">{{ row.entry_price ?? '--' }}</template>
            </el-table-column>
            <el-table-column label="T+1" width="80" align="center">
              <template #default="{ row }">
                <span :style="{ color: retColor(row.outcome?.r_t1) }">{{ fmtRet(row.outcome?.r_t1) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="T+5" width="80" align="center">
              <template #default="{ row }">
                <span :style="{ color: retColor(row.outcome?.r_t5) }">{{ fmtRet(row.outcome?.r_t5) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="T+10" width="80" align="center">
              <template #default="{ row }">
                <span :style="{ color: retColor(row.outcome?.r_t10) }">{{ fmtRet(row.outcome?.r_t10) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="90" align="center">
              <template #default="{ row }">
                <el-tag :type="outTag(row.outcome?.status)" size="small">{{ outLabel(row.outcome?.status) }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="理由" min-width="200">
              <template #default="{ row }">
                <span class="text-xs text-gray-500">{{ (row.reasons || []).join('；') }}</span>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>

      <!-- 搜索添加 -->
      <el-tab-pane label="搜索添加" name="search">
        <el-card shadow="never">
          <div class="flex gap-2 mb-3">
            <el-input v-model="searchQ" placeholder="输入 ETF 代码或名称关键字，如 半导体 / 588" clearable
                      style="width: 320px" @keyup.enter="doSearch" />
            <el-button type="primary" :loading="searching" @click="doSearch">搜索</el-button>
          </div>
          <el-table :data="searchResults" size="small" stripe max-height="420">
            <el-table-column prop="code" label="代码" width="100" />
            <el-table-column prop="name" label="名称" min-width="160" />
            <el-table-column prop="price" label="现价" width="90" align="center" />
            <el-table-column label="当日涨幅" width="100" align="center">
              <template #default="{ row }">
                <span :style="{ color: retColor(row.pct) }">{{ fmtRet(row.pct) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="170" align="center">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="addToPool(row as EtfSearchItem)">入池</el-button>
                <el-button link type="danger" size="small" @click="addAndHold(row as EtfSearchItem)">入池并持仓</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>

      <!-- 全市场热榜 -->
      <el-tab-pane label="全市场热榜" name="hot">
        <el-card shadow="never">
          <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <div class="font-bold mb-2 text-sm">当日涨幅榜</div>
              <el-table :data="hotlist?.pct || []" size="small" stripe max-height="420">
                <el-table-column prop="code" label="代码" width="100" />
                <el-table-column prop="name" label="名称" min-width="150" />
                <el-table-column label="涨幅" width="90" align="center">
                  <template #default="{ row }">
                    <span :style="{ color: retColor(row.pct) }">{{ fmtRet(row.pct) }}</span>
                  </template>
                </el-table-column>
              </el-table>
            </div>
            <div>
              <div class="font-bold mb-2 text-sm">成交量榜</div>
              <el-table :data="hotlist?.volume || []" size="small" stripe max-height="420">
                <el-table-column prop="code" label="代码" width="100" />
                <el-table-column prop="name" label="名称" min-width="150" />
                <el-table-column label="现价" width="90" align="center">
                  <template #default="{ row }">{{ row.price ?? '--' }}</template>
                </el-table-column>
              </el-table>
            </div>
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<style scoped>
.cost-edit {
  cursor: pointer;
  border-bottom: 1px dashed var(--el-color-primary);
  color: var(--el-color-primary);
}
.cost-edit:hover {
  opacity: 0.8;
}
</style>
