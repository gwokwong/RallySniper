<!-- 页面底部：系统名 + 版本号（版本号来源后端 VERSION 文件，每次提交自增） -->
<template>
  <footer class="app-footer text-xs text-g-600">
    <span class="app-footer__left">主升浪捕手 · 主升浪 / 洗盘反包 / 涨停接力</span>
    <ElTooltip placement="top" :show-after="200">
      <template #content>
        <div class="text-xs leading-relaxed">
          <div>版本：{{ info.version }}</div>
          <div v-if="info.git_hash">提交：{{ info.git_hash }}<span v-if="info.git_branch"> ({{ info.git_branch }})</span></div>
          <div v-if="info.started_at">服务启动：{{ info.started_at }}</div>
        </div>
      </template>
      <span class="app-footer__ver">{{ info.label || '—' }}</span>
    </ElTooltip>
  </footer>
</template>

<script setup lang="ts">
  import { onMounted, reactive } from 'vue'
  import { fetchAppVersion, type AppVersion } from '@/api/app'

  defineOptions({ name: 'ArtAppFooter' })

  const info = reactive<AppVersion>({
    version: '',
    label: '',
    git_hash: '',
    git_branch: '',
    started_at: ''
  })

  onMounted(async () => {
    try {
      // 接口失败不打扰用户：底部只留占位，不影响主流程
      const data = await fetchAppVersion()
      if (data) Object.assign(info, data)
    } catch {
      info.label = ''
    }
  })
</script>

<style lang="scss" scoped>
  .app-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    box-sizing: border-box;
    width: calc(100% - 40px);
    margin: 0 auto;
    padding: 8px 20px 14px;
    user-select: none;

    &__left {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    &__ver {
      flex-shrink: 0;
      margin-left: 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      cursor: help;
      opacity: 0.85;
    }
  }
</style>
