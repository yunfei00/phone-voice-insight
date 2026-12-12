<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { getStructuredModelPool } from '@/api'
import type { StructuredModelPoolStatus } from '@/types/api'

const models = ref<StructuredModelPoolStatus[]>([])
const error = ref(false)
let timer: ReturnType<typeof setInterval> | undefined
let disposed = false
let loading = false
const labels: Record<StructuredModelPoolStatus['status'], string> = {
  DISABLED: '已停用',
  COOLDOWN: '冷却中 · 自动恢复',
  RUNNING: '执行中',
  AVAILABLE: '最近调用成功',
  UNKNOWN: '待验证',
}

async function refresh(): Promise<void> {
  if (loading || disposed) return
  loading = true
  try {
    const result = await getStructuredModelPool()
    if (!disposed) {
      models.value = result.models
      error.value = false
    }
  } catch {
    if (!disposed) error.value = true
  } finally {
    loading = false
  }
}

onMounted(() => {
  void refresh()
  timer = setInterval(() => void refresh(), 10000)
})
onUnmounted(() => {
  disposed = true
  if (timer) clearInterval(timer)
})
</script>

<template>
  <el-card v-if="models.length" shadow="never">
    <template #header><strong>多模型运行状态</strong></template>
    <el-alert
      v-if="error"
      title="状态刷新失败，当前显示上次结果"
      type="warning"
      :closable="false"
    />
    <el-table :data="models">
      <el-table-column prop="name" label="模型配置" min-width="120" />
      <el-table-column prop="model" label="模型名称" min-width="140" show-overflow-tooltip />
      <el-table-column label="状态" min-width="140">
        <template #default="{ row }">
          <el-tag
            :type="
              row.status === 'RUNNING' || row.status === 'AVAILABLE'
                ? 'success'
                : row.status === 'COOLDOWN'
                  ? 'warning'
                  : 'info'
            "
          >
            {{ labels[row.status as StructuredModelPoolStatus['status']] }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="执行 / 并发" width="120">
        <template #default="{ row }">{{ row.running }} / {{ row.concurrency }}</template>
      </el-table-column>
      <el-table-column prop="last_error" label="最近异常" min-width="160" show-overflow-tooltip />
    </el-table>
    <p>模型状态根据真实任务调用更新；全部不可用时保留待处理任务并自动重试。</p>
  </el-card>
</template>
