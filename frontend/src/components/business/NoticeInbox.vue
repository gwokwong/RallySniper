<script setup lang="ts">
  import { computed, ref, watch } from 'vue'
  import { ElMessage } from 'element-plus'
  import type { NoticeItem } from '@/api/monitor'
  import { useNotificationStore } from '@/store/modules/notification'

  const props = defineProps<{
    modelValue: boolean
    initialNotice?: NoticeItem
    appendTo?: HTMLElement
  }>()
  const emit = defineEmits<{ 'update:modelValue': [value: boolean] }>()
  const store = useNotificationStore()
  const selected = ref<NoticeItem>()
  const query = ref('')
  const unreadOnly = ref(false)
  const loading = ref(false)
  const error = ref(false)
  const items = computed(() =>
    store.items.filter(
      (item) =>
        (!unreadOnly.value || !item.read) &&
        (!query.value.trim() ||
          [
            item.title,
            item.email_body ?? item.body,
            ...(item.email_signals ?? item.signals ?? []).map((s) => `${s.name} ${s.code}`)
          ]
            .join(' ')
            .toLowerCase()
            .includes(query.value.trim().toLowerCase()))
    )
  )
  const body = computed(() => selected.value?.email_body ?? selected.value?.body ?? '')
  const signals = computed(() =>
    (selected.value?.email_signals ?? selected.value?.signals ?? []).filter(
      (s) => s.strategy !== '操作纪律' && s.stage_label !== '纪律卡'
    )
  )
  const number = (value: unknown, suffix = '') =>
    typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) + suffix : '—'
  const reasons = (value: unknown) => (Array.isArray(value) ? value.join('；') : value || '—')
  const quoteTime = (value?: string, date?: string) =>
    value && /^[0-9]{14}$/.test(value)
      ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)} ${value.slice(8, 10)}:${value.slice(10, 12)}:${value.slice(12)}`
      : value || date || '—'

  function open(item: NoticeItem) {
    selected.value = item
    if (!item.read) store.markRead(item.id)
  }
  async function load() {
    loading.value = true
    error.value = false
    try {
      await store.load(200, false)
      if (selected.value) {
        selected.value =
          store.items.find((item) => item.id === selected.value?.id) || selected.value
        if (!selected.value.read) store.markRead(selected.value.id)
      }
    } catch {
      error.value = true
      ElMessage.error('站内信加载失败，请重试')
    } finally {
      loading.value = false
    }
  }
  watch(
    () => props.modelValue,
    (visible) => {
      if (!visible) return
      query.value = ''
      unreadOnly.value = false
      selected.value = undefined
      if (props.initialNotice) open(props.initialNotice)
      load()
    }
  )
</script>

<template>
  <ElDrawer
    :model-value="modelValue"
    title="站内信"
    size="min(980px, 100vw)"
    :append-to="appendTo || 'body'"
    append-to-body
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="inbox-toolbar">
      <ElButton v-if="selected" @click="selected = undefined">返回列表</ElButton>
      <template v-else>
        <ElInput v-model="query" placeholder="搜索标题、正文或股票" clearable />
        <ElCheckbox v-model="unreadOnly">仅未读</ElCheckbox>
        <ElButton @click="store.markRead()">全部已读</ElButton>
      </template>
      <ElButton :loading="loading" @click="load">刷新</ElButton>
    </div>
    <ElAlert v-if="error" title="最新消息读取失败，可点击刷新重试" type="error" :closable="false" />
    <article v-if="selected" class="notice-detail">
      <h2>{{ selected.title }}</h2>
      <p class="notice-meta">{{ selected.time.replace('T', ' ') }} · 消息生成时间</p>
      <pre class="notice-body">{{ body || '（无正文）' }}</pre>
      <ElTable v-if="signals.length" :data="signals" border stripe>
        <ElTableColumn prop="code" label="代码" width="85" />
        <ElTableColumn prop="name" label="名称" min-width="100" />
        <ElTableColumn prop="strategy" label="战法" min-width="120" />
        <ElTableColumn label="阶段" min-width="120">
          <template #default="{ row }">{{ row.stage_label || row.stage || '—' }}</template>
        </ElTableColumn>
        <ElTableColumn label="消息记录价" width="110">
          <template #default="{ row }">{{ number(row.price) }}</template>
        </ElTableColumn>
        <ElTableColumn label="当时涨跌幅" width="110">
          <template #default="{ row }">{{ number(row.change_pct, '%') }}</template>
        </ElTableColumn>
        <ElTableColumn label="量比" width="95">
          <template #default="{ row }">{{ number(row.volume_ratio, '倍') }}</template>
        </ElTableColumn>
        <ElTableColumn label="换手率" width="95">
          <template #default="{ row }">{{ number(row.turnover, '%') }}</template>
        </ElTableColumn>
        <ElTableColumn label="主力净流入（元）" width="150">
          <template #default="{ row }">{{ number(row.net_inflow) }}</template>
        </ElTableColumn>
        <ElTableColumn label="行情时间" min-width="175">
          <template #default="{ row }">{{ quoteTime(row.quote_time, row.date) }}</template>
        </ElTableColumn>
        <ElTableColumn label="信号与依据" min-width="260">
          <template #default="{ row }">{{ row.signal }} {{ reasons(row.reasons) }}</template>
        </ElTableColumn>
      </ElTable>
    </article>
    <div v-else v-loading="loading" class="inbox-list">
      <p class="notice-meta">保留最近 {{ store.items.length }} 条消息，点击查看全文及信号明细。</p>
      <button v-for="item in items" :key="item.id" class="inbox-item" @click="open(item)">
        <div class="notice-title"
          ><span v-if="!item.read" class="unread-dot"></span>{{ item.title }}</div
        >
        <time class="notice-meta">{{ item.time.replace('T', ' ') }}</time>
        <p class="notice-preview">{{ item.email_body ?? item.body }}</p>
      </button>
      <ElEmpty v-if="!loading && !items.length && !error" description="暂无符合条件的站内信" />
    </div>
  </ElDrawer>
</template>

<style scoped>
  .inbox-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px;
    margin-bottom: 20px;
  }
  .inbox-toolbar .el-input {
    flex: 1;
    min-width: 180px;
  }
  .notice-detail h2 {
    font-size: 20px;
    line-height: 1.6;
    overflow-wrap: anywhere;
  }
  .notice-detail {
    color: var(--el-text-color-primary);
    font-size: 14px;
  }
  .notice-meta {
    color: var(--el-text-color-secondary);
    font-size: 12px;
    margin: 8px 0;
  }
  .notice-body {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    font: inherit;
    line-height: 1.9;
    margin: 20px 0;
  }
  .inbox-item {
    display: block;
    width: 100%;
    padding: 16px 0;
    text-align: left;
    color: var(--el-text-color-primary);
    border-bottom: 1px solid var(--el-border-color-lighter);
    cursor: pointer;
  }
  .inbox-item:hover {
    color: var(--el-color-primary);
  }
  .notice-title {
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .unread-dot {
    display: inline-block;
    width: 7px;
    height: 7px;
    margin-right: 8px;
    border-radius: 50%;
    background: var(--el-color-primary);
  }
  .notice-preview {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    color: var(--el-text-color-secondary);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    margin-top: 8px;
  }
</style>
