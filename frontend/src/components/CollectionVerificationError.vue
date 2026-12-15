<script setup lang="ts">
import { computed } from 'vue'

import { failedThreads, isFullVerificationError } from '@/utils/collectionErrors'

const props = defineProps<{ message: string; report?: Record<string, unknown> }>()
const threads = computed(() => failedThreads(props.message, props.report))
const verificationFailed = computed(() => isFullVerificationError(props.message))
</script>

<template>
  <div class="verification-error">
    <template v-if="verificationFailed && threads.length">
      <div>全量采集完整性校验失败 · 未解决帖子</div>
      <div class="failed-thread-links">
        <a
          v-for="thread in threads"
          :key="thread.id"
          :href="thread.url"
          target="_blank"
          rel="noopener noreferrer"
          :title="thread.reason || thread.title || '打开荣耀俱乐部原帖'"
        >
          {{ thread.title || `帖子 ${thread.id}` }}
        </a>
      </div>
      <small v-if="!report && threads.length >= 20"
        >摘要最多显示20帖，完整列表请查看运行历史中的任务详情。</small
      >
    </template>
    <span v-else>{{ message || '—' }}</span>
  </div>
</template>

<style scoped>
.verification-error {
  overflow-wrap: anywhere;
}
.failed-thread-links {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-top: 6px;
}
.failed-thread-links a {
  color: var(--el-color-primary);
  text-decoration: underline;
}
</style>
