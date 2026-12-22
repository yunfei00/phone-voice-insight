<script setup lang="ts">
import { computed } from 'vue'
import AssistantChart, { type ChartSpec } from '@/components/assistant/AssistantChart.vue'

const props = defineProps<{ result: Record<string, unknown> }>()
const emit = defineEmits<{ drilldown: [question: string] }>()

type Row = Record<string, unknown>

const chart = computed(() => props.result.chart as ChartSpec | undefined)
const additionalCharts = computed(() => chart.value?.additional_charts || [])
const overview = computed<Row | null>(() => {
  const value = props.result.overview
  return value && typeof value === 'object' ? (value as Row) : null
})
const products = computed<Row[]>(() =>
  Array.isArray(props.result.products) ? (props.result.products as Row[]) : [],
)
const catalogProducts = computed(() => products.value.filter((row) => !row.overview))
const comparedProducts = computed(() => products.value.filter((row) => row.overview))
const posts = computed<Row[]>(() =>
  Array.isArray(props.result.posts) ? (props.result.posts as Row[]) : [],
)
const meta = computed<Row>(() =>
  props.result.meta && typeof props.result.meta === 'object' ? (props.result.meta as Row) : {},
)

const severeIssues = computed<Row[] | null>(() =>
  meta.value.min_severity && Array.isArray(props.result.issues)
    ? (props.result.issues as Row[])
    : null,
)

const hasResult = computed(() =>
  [
    chart.value,
    overview.value,
    products.value.length,
    severeIssues.value,
    posts.value.length,
    meta.value.scope_note,
  ].some(Boolean),
)
const dateRange = computed(() =>
  meta.value.start_date && meta.value.end_date
    ? `时间范围：${meta.value.start_date} 至 ${meta.value.end_date}`
    : '',
)

function drilldown(payload: { chartTitle: string; name: string; value: number | string }) {
  emit(
    'drilldown',
    `请进一步分析图表“${payload.chartTitle}”中的“${payload.name}”（数值：${payload.value}），查看相关问题及原始证据。`,
  )
}

function productMetric(row: Row, name: string): unknown {
  const value = row.overview
  return value && typeof value === 'object' ? (value as Row)[name] : undefined
}
</script>

<template>
  <section v-if="hasResult" class="tool-result">
    <AssistantChart v-if="chart" :spec="chart" @drilldown="drilldown" />
    <AssistantChart
      v-for="item in additionalCharts"
      :key="item.chart_id"
      :spec="{ ...item, meta: chart?.meta }"
      @drilldown="drilldown"
    />
    <div v-if="overview" class="metric-grid">
      <div>
        <span>原始反馈</span><strong>{{ overview.raw_feedback ?? '—' }}</strong>
      </div>
      <div>
        <span>有效反馈</span><strong>{{ overview.valid_feedback ?? '—' }}</strong>
      </div>
      <div>
        <span>AI 已分析</span><strong>{{ overview.ai_analyzed ?? '—' }}</strong>
      </div>
      <div>
        <span>明确问题</span><strong>{{ overview.explicit_issue_feedback ?? '—' }}</strong>
      </div>
    </div>
    <el-table
      v-if="catalogProducts.length"
      :data="catalogProducts"
      size="small"
      class="compare-table"
    >
      <el-table-column label="产品" min-width="130">
        <template #default="{ row }">{{ row.name ?? row.product_name ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="品牌" min-width="90">
        <template #default="{ row }">{{ row.brand__name ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="帖子数" width="90">
        <template #default="{ row }">{{ row.post_count ?? '—' }}</template>
      </el-table-column>
    </el-table>
    <el-table
      v-if="comparedProducts.length"
      :data="comparedProducts"
      size="small"
      class="compare-table"
    >
      <el-table-column label="产品" min-width="130">
        <template #default="{ row }">{{ row.product_name ?? row.name ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="有效反馈" width="90">
        <template #default="{ row }">{{ productMetric(row, 'valid_feedback') ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="AI 已分析" width="90">
        <template #default="{ row }">{{ productMetric(row, 'ai_analyzed') ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="明确问题" width="90">
        <template #default="{ row }">{{
          productMetric(row, 'explicit_issue_feedback') ?? '—'
        }}</template>
      </el-table-column>
    </el-table>
    <template v-if="severeIssues">
      <el-table v-if="severeIssues.length" :data="severeIssues" size="small" class="compare-table">
        <el-table-column prop="name" label="问题" min-width="150" />
        <el-table-column label="严重程度" width="90">
          <template #default="{ row }">{{
            row.severity === 'CRITICAL' ? '严重' : row.severity === 'HIGH' ? '高' : '—'
          }}</template>
        </el-table-column>
        <el-table-column label="反馈数" width="90">
          <template #default="{ row }">{{ row.feedback_count ?? '—' }}</template>
        </el-table-column>
      </el-table>
      <p v-else class="scope">当前统计范围内暂无符合严重程度条件的问题反馈。</p>
      <p v-if="Number(meta.total_issue_count) > severeIssues.length" class="scope">
        共 {{ meta.total_issue_count }} 个问题，当前展示 {{ severeIssues.length }} 个。
      </p>
    </template>
    <div v-if="posts.length" class="retrieval-note">
      已检索 {{ posts.length }} 个真实帖子
      <span v-if="meta.vector_status"> · 向量检索：{{ meta.vector_status }}</span>
    </div>
    <p v-if="dateRange && !chart" class="scope">{{ dateRange }}</p>
    <p v-if="meta.sample_size !== undefined && !chart" class="scope">
      样本量：{{ meta.sample_size }}
    </p>
    <p v-if="meta.scope_note && !chart" class="scope">统计口径：{{ meta.scope_note }}</p>
  </section>
</template>

<style scoped>
.tool-result {
  margin: 12px 0;
  padding: 12px;
  border: 1px solid #29435c;
  border-radius: 10px;
  background: #0a192a;
}
.metric-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.metric-grid div {
  padding: 10px;
  border: 1px solid #29435c;
  border-radius: 8px;
  background: #12283f;
}
.metric-grid span,
.scope,
.retrieval-note {
  color: #96adc6;
  font-size: 12px;
}
.metric-grid strong {
  display: block;
  margin-top: 4px;
  color: #42d6c6;
  font-size: 20px;
}
.compare-table {
  --el-table-bg-color: #12283f;
  --el-table-tr-bg-color: #12283f;
  --el-table-header-bg-color: #0a192a;
  --el-table-text-color: #edf5ff;
  --el-table-header-text-color: #96adc6;
  --el-table-border-color: #29435c;
}
.retrieval-note,
.scope {
  margin: 9px 0 0;
}
@media (max-width: 640px) {
  .metric-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
