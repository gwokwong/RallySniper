<script setup lang="ts">
import { ref, onMounted, onUnmounted, onActivated, onDeactivated } from 'vue'
import { ElMessage } from 'element-plus'
import { monitorApi, type IntradayWzqStatus } from '@/api/monitor'

const data = ref<IntradayWzqStatus | null>(null)
const scanning = ref(false)
const loading = ref(false)
const error = ref('')
let timer: ReturnType<typeof setInterval> | undefined

async function load() {
  if (loading.value) return
  loading.value = true
  try {
    data.value = await monitorApi.intradayWzq()
    error.value = ''
  } catch {
    error.value = '弱转强状态读取失败，请重试'
  } finally {
    loading.value = false
  }
}

async function scan() {
  scanning.value = true
  try {
    data.value = await monitorApi.intradayWzqScan()
    error.value = ''
    const result = data.value.scan_result
    if (result?.reason) ElMessage.info(result.reason)
    else ElMessage.success('扫描完成，符合条件的状态变化已发送提醒')
  } catch {
    error.value = '扫描失败，请检查状态后重试'
  } finally {
    scanning.value = false
  }
}

function start() {
  if (timer) return
  load()
  timer = setInterval(load, 45000)
}
function stop() {
  if (timer) clearInterval(timer)
  timer = undefined
}
const price = (value?: number) => value == null ? '--' : value.toFixed(3)
onMounted(start)
onActivated(start)
onDeactivated(stop)
onUnmounted(stop)
</script>

<template>
  <ElCard shadow="never" class="mb-4">
    <div class="flex items-center justify-between flex-wrap gap-2">
      <div class="flex items-center gap-2">
        <span class="font-semibold">盘中弱转强 · 昨日断板 / 炸板</span>
        <ElTag :type="data?.enabled ? 'success' : 'info'" size="small">{{ data?.enabled ? '监控已开启' : '监控未开启' }}</ElTag>
        <ElTag type="warning" size="small">规则待验证</ElTag>
      </div>
      <div class="flex gap-2">
        <ElButton :loading="loading" @click="load">刷新状态</ElButton>
        <ElButton type="primary" plain :loading="scanning" :disabled="!data?.enabled" @click="scan">立即检测并提醒</ElButton>
      </div>
    </div>
    <p class="text-sm text-gray-500 mt-2">
      今日先弱 → 收复开盘价、昨收与分时均价 → 放量突破此前高点 → 至少45秒新行情确认。
      仅买入候选提醒，不自动下单；超过最高接受价放弃追价。当天新买A股不能当日卖出。
    </p>
    <p class="text-xs text-gray-500 my-2">
      会话 {{ data?.date || '--' }} · 候选基准 {{ data?.prev_date || '--' }} ·
      每 {{ data?.interval_seconds || 45 }} 秒检测 · 上次扫描 {{ data?.last_scan || '待扫描' }}
    </p>
    <ElAlert v-if="error || data?.error || data?.gate" class="my-2" type="warning" :closable="false" :title="error || data?.error || data?.gate || ''" />
    <ElTable :data="data?.items || []" size="small" empty-text="暂无候选；盘中首次检测时从上一交易日日线建立名单">
      <ElTableColumn prop="name" label="股票" min-width="110">
        <template #default="{ row }">{{ row.name }}<div class="text-xs text-gray-400">{{ row.code }} · {{ row.background }}</div></template>
      </ElTableColumn>
      <ElTableColumn label="检测状态" min-width="130">
        <template #default="{ row }">
          <ElTag :type="row.actionable ? 'danger' : 'info'" size="small">{{ row.stage_label }}</ElTag>
          <div v-if="row.stage === 'confirmed' && !row.actionable" class="text-xs text-gray-500">当前不可执行 / 待新行情</div>
        </template>
      </ElTableColumn>
      <ElTableColumn label="现价 / 均价" min-width="125">
        <template #default="{ row }">{{ price(row.price) }} / {{ price(row.vwap) }}</template>
      </ElTableColumn>
      <ElTableColumn label="触发 / 最高接受" min-width="145">
        <template #default="{ row }">{{ price(row.trigger_price) }} / {{ price(row.max_buy) }}</template>
      </ElTableColumn>
      <ElTableColumn label="防守 / 昨日低点" min-width="145">
        <template #default="{ row }">{{ price(row.defense) }} / {{ price(row.stop) }}</template>
      </ElTableColumn>
      <ElTableColumn label="行情时间 / 原因" min-width="260">
        <template #default="{ row }">
          <div>{{ row.quote_time || '--' }}</div>
          <div class="text-xs text-gray-500">{{ row.note }}</div>
          <div v-if="row.delivery_error" class="text-xs text-red-600">{{ row.delivery_error }}</div>
        </template>
      </ElTableColumn>
    </ElTable>
  </ElCard>
</template>
