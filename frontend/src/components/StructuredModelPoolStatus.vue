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
      <el-table-column label="已处理（条）" width="120" sortable prop="processed_count">
        <template #default="{ row }">
          <strong>{{ row.processed_count?.toLocaleString() ?? '—' }}</strong>
        </template>
      </el-table-column>
      <el-table-column label="失败次数" width="100" sortable prop="failed_attempts">
        <template #default="{ row }">{{ row.failed_attempts?.toLocaleString() ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="Ollama 加载状态" min-width="150">
        <template #default="{ row }">
          <span v-if="!row.ollama_keep_alive">—</span>
          <span v-else-if="row.ollama_loaded == null">状态未知</span>
          <span v-else-if="!row.ollama_loaded">未加载</span>
          <span v-else
            >已加载{{
              row.ollama_gpu_percent == null ? '' : ' · GPU ' + row.ollama_gpu_percent + '%'
            }}</span
          >
        </template>
      </el-table-column>
      <el-table-column label="平均耗时" width="110" prop="average_latency_ms" sortable>
        <template #default="{ row }">
          {{
            row.average_latency_ms == null ? '—' : (row.average_latency_ms / 1000).toFixed(1) + ' s'
          }}
        </template>
      </el-table-column>
      <el-table-column label="最近异常" min-width="220" show-overflow-tooltip>
        <template #default="{ row }">
          {{ [row.last_error, row.last_error_detail].filter(Boolean).join(' · ') || '—' }}
        </template>
      </el-table-column>
    </el-table>
    <p>已处理为该模型累计成功分析的去重记录数，失败次数含失败后重试的分析尝试。</p>
    <p>历史记录仅统计可确认归属的模型；任务暂停或 Worker 中断不计为模型分析失败。</p>
    <p>平均耗时为成功分析记录的响应耗时统计；加载状态仅查询 Ollama，不触发模型加载。</p>
  </el-card>
</template>
