<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getStructuredModelPool, resetStructuredModelStatistics } from '@/api'
import type { StructuredModelPoolStatus } from '@/types/api'

const models = ref<StructuredModelPoolStatus[]>([])
const error = ref(false)
const scope = ref<'current' | 'history'>('current')
const resetAt = ref<string | null>(null)
const resetting = ref(false)
const refreshing = ref(false)
let generation = 0
let timer: ReturnType<typeof setInterval> | undefined
let disposed = false
const labels: Record<StructuredModelPoolStatus['status'], string> = {
  DISABLED: '已停用',
  COOLDOWN: '冷却中 · 自动恢复',
  RUNNING: '执行中',
  AVAILABLE: '最近调用成功',
  UNKNOWN: '待验证',
}

async function refresh(): Promise<void> {
  if (refreshing.value || resetting.value || disposed) return
  const requestGeneration = generation
  refreshing.value = true
  try {
    const result = await getStructuredModelPool(scope.value)
    if (!disposed && requestGeneration === generation) {
      models.value = result.models
      resetAt.value = result.reset_at
      error.value = false
    }
  } catch {
    if (!disposed && requestGeneration === generation) error.value = true
  } finally {
    refreshing.value = false
    if (!disposed && requestGeneration !== generation && !resetting.value) void refresh()
  }
}

function changeScope(): void {
  generation += 1
  models.value = []
  void refresh()
}

async function resetStatistics(): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '所有模型将从现在开始重新计数。历史结果、原始数据、冷却状态和运行任务均不受影响；本次重置前已开始的分析不计入新统计。',
      '重置模型统计',
      { type: 'warning', confirmButtonText: '确认重置', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  resetting.value = true
  generation += 1
  try {
    const result = await resetStructuredModelStatistics()
    resetAt.value = result.reset_at
    scope.value = 'current'
    models.value = []
    ElMessage.success('已重置模型统计')
  } catch {
    ElMessage.error('重置失败，请重试')
  } finally {
    resetting.value = false
    void refresh()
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
  <el-card v-if="models.length || resetting || refreshing || error" shadow="never">
    <template #header>
      <div class="pool-header">
        <strong>多模型运行状态</strong>
        <div class="pool-actions">
          <el-radio-group v-model="scope" :disabled="resetting" @change="changeScope">
            <el-radio-button value="current">当前统计</el-radio-button>
            <el-radio-button value="history">历史累计</el-radio-button>
          </el-radio-group>
          <el-button :loading="resetting" :disabled="!models.length" @click="resetStatistics">
            重置模型统计
          </el-button>
        </div>
      </div>
    </template>
    <p v-if="scope === 'current' && resetAt">
      统计起点：{{ new Date(resetAt).toLocaleString() }}（重置后开始的分析）
    </p>
    <p v-else>统计范围：历史累计</p>
    <el-alert
      v-if="error"
      title="状态刷新失败，当前显示上次结果"
      type="warning"
      :closable="false"
    />
    <el-table :data="models">
      <el-table-column prop="name" label="模型配置" min-width="120">
        <template #default="{ row }">
          {{ row.name }}
          <el-tag size="small" :type="row.supports_vision ? 'success' : 'info'">
            {{ row.supports_vision ? '视觉' : '文本' }}
          </el-tag>
        </template>
      </el-table-column>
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
      <el-table-column label="成功处理（条）" width="155" sortable prop="processed_count">
        <template #default="{ row }">
          <strong>{{ row.processed_count?.toLocaleString() ?? '—' }}</strong>
          <div class="vision-counts">
            视觉 {{ row.vision_processed_count ?? 0 }} · 降级 {{ row.text_fallback_count ?? 0 }}
          </div>
        </template>
      </el-table-column>
      <el-table-column label="分析失败（次）" width="100" sortable prop="failed_attempts">
        <template #default="{ row }">{{ row.failed_attempts?.toLocaleString() ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="成功率" width="100" sortable prop="success_rate">
        <template #default="{ row }">{{
          row.success_rate == null ? '—' : row.success_rate + '%'
        }}</template>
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
    <p>
      成功处理为所选统计范围内的去重记录数；成功率按成功与失败的分析执行次数计算，不是最终任务成功率。
    </p>
    <p>历史记录仅统计可确认归属的模型；任务暂停或 Worker 中断不计为模型分析失败。</p>
    <p>平均耗时为成功分析记录的响应耗时统计；加载状态仅查询 Ollama，不触发模型加载。</p>
  </el-card>
</template>

<style scoped>
.pool-header,
.pool-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}
</style>
