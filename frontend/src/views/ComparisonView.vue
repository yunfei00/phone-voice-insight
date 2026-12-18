<script setup lang="ts">
import type { EChartsOption } from 'echarts'
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { getDashboardComparison, getProducts, getTaxonomy } from '@/api'
import DashboardFilters from '@/components/DashboardFilters.vue'
import TechChart from '@/components/TechChart.vue'
import type {
  DashboardComparison,
  DashboardFilters as FilterValues,
  Product,
  TaxonomyDefinition,
} from '@/types/api'

const router = useRouter()
const route = useRoute()
const preferenceKey = 'pvi:comparison:filters:v1'
function savedFilters(): FilterValues {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(preferenceKey) || '{}')
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
    const saved = value as Record<string, unknown>
    return {
      source_id: typeof saved.source_id === 'number' ? saved.source_id : undefined,
      start_date: typeof saved.start_date === 'string' ? saved.start_date : '',
      end_date: typeof saved.end_date === 'string' ? saved.end_date : '',
    }
  } catch {
    return {}
  }
}
const previous = savedFilters()
const filters = ref<FilterValues>({
  source_id:
    route.query.source_id !== undefined ? Number(route.query.source_id) : previous.source_id,
  start_date:
    typeof route.query.start_date === 'string' ? route.query.start_date : previous.start_date || '',
  end_date:
    typeof route.query.end_date === 'string' ? route.query.end_date : previous.end_date || '',
})
function changeFilters(): void {
  try {
    window.localStorage.setItem(preferenceKey, JSON.stringify(filters.value))
  } catch {
    // The page remains usable when local storage is unavailable.
  }
  void load()
}
const products = ref<Product[]>([])
const leftId = ref<number>()
const rightId = ref<number>()
const data = ref<DashboardComparison>()
const taxonomy = ref<TaxonomyDefinition>()
const selectedCategory = ref('')
const selectedTopics = ref<string[]>([])
const topicOptions = computed(() =>
  (taxonomy.value?.domains || [])
    .filter((domain) => domain.enabled)
    .flatMap((domain) =>
      domain.children
        .filter((topic) => topic.enabled)
        .map((topic) => ({ ...topic, domainName: domain.name, domainCode: domain.tag_id })),
    )
    .filter((topic) => !selectedCategory.value || topic.domainCode === selectedCategory.value),
)
const chartRows = computed(() => {
  const rows = selectedCategory.value
    ? data.value?.topic_comparisons || []
    : data.value?.categories || []
  const value = (row: (typeof rows)[number]) =>
    mode.value === 'count'
      ? row.left.feedback_count + row.right.feedback_count
      : (row.left.ratio || 0) + (row.right.ratio || 0)
  return [...rows].sort((left, right) => {
    const difference = value(right) - value(left)
    return difference || left.name.localeCompare(right.name, 'zh-CN')
  })
})
const chartHeight = computed(() => `${Math.max(440, chartRows.value.length * 54 + 130)}px`)
const loading = ref(false)
const error = ref('')
const mode = ref<'count' | 'ratio'>('ratio')
const issueRate = (side: DashboardComparison['left']): string =>
  side.valid_feedback > 0
    ? `${((100 * side.explicit_issue_feedback) / side.valid_feedback).toFixed(1)}%`
    : '暂无数据'
const comparisonSummary = computed(() => {
  if (!data.value) return '请选择两款产品进行比较。'
  const left = data.value.left,
    right = data.value.right
  if (!left.valid_feedback || !right.valid_feedback)
    return '至少一款产品缺少有效反馈，暂不能比较问题反馈占比。'
  const gap = (
    100 *
    (left.explicit_issue_feedback / left.valid_feedback -
      right.explicit_issue_feedback / right.valid_feedback)
  ).toFixed(1)
  return `${left.product_name} 的问题反馈占比为 ${issueRate(left)}，${right.product_name} 为 ${issueRate(right)}，相差 ${Math.abs(Number(gap)).toFixed(1)} 个百分点。此结果仅代表收集到的有效反馈，不代表产品真实故障率或质量排名。`
})

const chartOption = computed<EChartsOption>(() => ({
  tooltip: {
    trigger: 'axis',
    axisPointer: { type: 'shadow' },
    valueFormatter: (value: unknown) =>
      mode.value === 'ratio' ? `${Number(value).toFixed(1)}%` : `${String(value)} 条`,
  },
  legend: {
    type: 'scroll',
    top: 8,
    right: 12,
    textStyle: { color: '#96adc6' },
  },
  grid: { left: 118, right: 76, top: 58, bottom: 34, containLabel: true },
  xAxis: {
    type: 'value',
    axisLabel: {
      color: '#96adc6',
      formatter: mode.value === 'ratio' ? '{value}%' : '{value} 条',
    },
    splitLine: { lineStyle: { color: '#29435c55' } },
  },
  yAxis: {
    type: 'category',
    data: chartRows.value.map((item) => item.name),
    inverse: true,
    axisLabel: { color: '#edf5ff', width: 104, overflow: 'truncate' },
  },
  series: data.value
    ? [
        {
          name: data.value.left.product_name,
          type: 'bar',
          data: chartRows.value.map((item) =>
            mode.value === 'count'
              ? item.left.feedback_count
              : Number(((item.left.ratio || 0) * 100).toFixed(1)),
          ),
          barMaxWidth: 22,
          barGap: '24%',
          label: {
            show: true,
            position: 'right',
            color: '#c9d9e8',
            formatter: mode.value === 'ratio' ? '{c}%' : '{c} 条',
          },
          itemStyle: { color: '#35b9f0', borderRadius: [0, 4, 4, 0] },
        },
        {
          name: data.value.right.product_name,
          type: 'bar',
          data: chartRows.value.map((item) =>
            mode.value === 'count'
              ? item.right.feedback_count
              : Number(((item.right.ratio || 0) * 100).toFixed(1)),
          ),
          barMaxWidth: 22,
          label: {
            show: true,
            position: 'right',
            color: '#c9d9e8',
            formatter: mode.value === 'ratio' ? '{c}%' : '{c} 条',
          },
          itemStyle: { color: '#42d6c6', borderRadius: [0, 4, 4, 0] },
        },
      ]
    : [],
}))

function changeCategory(value: string | undefined): void {
  selectedCategory.value = value || ''
  const domain = taxonomy.value?.domains.find((item) => item.tag_id === selectedCategory.value)
  selectedTopics.value =
    domain?.children.filter((item) => item.enabled).map((item) => item.tag_id) || []
  void load()
}

async function load(): Promise<void> {
  if (!leftId.value || !rightId.value || leftId.value === rightId.value) return
  loading.value = true
  error.value = ''
  try {
    data.value = await getDashboardComparison({
      ...filters.value,
      left_product_id: leftId.value,
      right_product_id: rightId.value,
      category: selectedCategory.value || undefined,
      topics: selectedCategory.value ? selectedTopics.value.join(',') : undefined,
    })
    await router.replace({
      query: {
        left_product_id: leftId.value,
        right_product_id: rightId.value,
        source_id: filters.value.source_id,
        start_date: filters.value.start_date,
        end_date: filters.value.end_date,
        category: selectedCategory.value || undefined,
        topics: selectedCategory.value ? selectedTopics.value.join(',') : undefined,
      },
    })
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '产品对比加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  const [productResponse, taxonomyResponse] = await Promise.all([
    getProducts({ page_size: 100, is_active: true, show_in_dashboard: true }),
    getTaxonomy(),
  ])
  products.value = productResponse.results
  taxonomy.value = taxonomyResponse
  const requestedCategory = typeof route.query.category === 'string' ? route.query.category : ''
  if (taxonomyResponse.domains.some((item) => item.enabled && item.tag_id === requestedCategory)) {
    selectedCategory.value = requestedCategory
    const domain = taxonomyResponse.domains.find((item) => item.tag_id === requestedCategory)
    const availableTopics =
      domain?.children.filter((item) => item.enabled).map((item) => item.tag_id) || []
    selectedTopics.value =
      typeof route.query.topics === 'string'
        ? route.query.topics.split(',').filter((code) => availableTopics.includes(code))
        : availableTopics
  }
  const requestedLeft = Number(route.query.left_product_id)
  const requestedRight = Number(route.query.right_product_id)
  leftId.value = products.value.some((item) => item.id === requestedLeft)
    ? requestedLeft
    : products.value.find((item) => item.name.replace(/\s/g, '') === '荣耀Power')?.id ||
      products.value[0]?.id
  rightId.value = products.value.some(
    (item) => item.id === requestedRight && item.id !== leftId.value,
  )
    ? requestedRight
    : products.value.find((item) => item.name.replace(/\s/g, '') === '荣耀Power2')?.id ||
      products.value.find((item) => item.id !== leftId.value)?.id
  await load()
})
</script>

<template>
  <div class="dashboard-page">
    <div class="page-header">
      <div>
        <p class="eyebrow">PRODUCT COMPARISON</p>
        <h1 class="page-title">产品对比中心</h1>
        <p class="page-description">使用相同时间和来源口径比较两款手机的真实用户声音</p>
      </div>
    </div>
    <section class="tech-panel compare-filters">
      <div class="product-selectors">
        <el-select v-model="leftId" placeholder="左侧产品" @change="load"
          ><el-option
            v-for="item in products"
            :key="item.id"
            :label="item.name"
            :value="item.id"
            :disabled="item.id === rightId" /></el-select
        ><span>VS</span
        ><el-select v-model="rightId" placeholder="右侧产品" @change="load"
          ><el-option
            v-for="item in products"
            :key="item.id"
            :label="item.name"
            :value="item.id"
            :disabled="item.id === leftId"
        /></el-select>
      </div>
      <DashboardFilters v-model="filters" compact :show-product="false" @change="changeFilters" />
      <div class="taxonomy-filters">
        <el-select
          v-model="selectedCategory"
          placeholder="选择一级分类"
          clearable
          @change="changeCategory"
        >
          <el-option
            v-for="domain in taxonomy?.domains.filter((item) => item.enabled) || []"
            :key="domain.tag_id"
            :label="domain.name"
            :value="domain.tag_id"
          />
        </el-select>
        <el-select
          v-model="selectedTopics"
          multiple
          collapse-tags
          collapse-tags-tooltip
          clearable
          :disabled="!selectedCategory"
          placeholder="选择二级分类（默认全部）"
          @change="load"
        >
          <el-option
            v-for="topic in topicOptions"
            :key="topic.tag_id"
            :label="topic.name"
            :value="topic.tag_id"
          />
        </el-select>
        <span v-if="selectedCategory" class="filter-hint">
          {{ selectedTopics.length }} / {{ topicOptions.length }} 个二级分类
        </span>
      </div>
    </section>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <el-alert
      v-if="data?.reliability_message"
      :title="data.reliability_message"
      type="warning"
      show-icon
      :closable="false"
      class="notice"
    />
    <section v-if="data" v-loading="loading" class="side-grid">
      <article
        v-for="side in [data.left, data.right]"
        :key="side.product_id"
        class="tech-panel product-side"
      >
        <h2>{{ side.product_name }}</h2>
        <div class="side-metrics">
          <span
            >用户问题率<strong>{{ issueRate(side) }}</strong
            ><small>明确问题反馈 / 有效反馈</small></span
          >
          <span
            >明确问题反馈<strong>{{ side.explicit_issue_feedback }}</strong></span
          >
          <span
            >有效样本<strong>{{ side.valid_feedback }}</strong
            ><small>用于评估对比可信度</small></span
          >
        </div>
      </article>
    </section>
    <section v-if="data" class="tech-panel comparison-summary">
      <h2>产品体验对比结论</h2>
      <p>{{ comparisonSummary }}</p>
      <small>对比采用相同来源与时间筛选；样本量、结构化分析覆盖率可能影响结果。</small>
    </section>
    <section class="tech-panel chart-section">
      <div class="panel-heading">
        <div>
          <h2>
            {{
              selectedCategory
                ? `${taxonomy?.domains.find((item) => item.tag_id === selectedCategory)?.name || '分类'} · 二级体验问题对比`
                : '一级分类整体对比'
            }}
          </h2>
          <p>数量按反馈条数展示；占比以各产品全部有效反馈为分母，并标注每项数值</p>
        </div>
        <el-radio-group v-model="mode" size="small"
          ><el-radio-button value="count">数量</el-radio-button
          ><el-radio-button value="ratio">占比</el-radio-button></el-radio-group
        >
      </div>
      <TechChart
        :option="chartOption"
        :loading="loading"
        :empty="!chartRows.length"
        :height="chartHeight"
      />
    </section>
    <section v-if="data" class="side-grid issue-grid">
      <article v-for="side in [data.left, data.right]" :key="side.product_id" class="tech-panel">
        <h2>{{ side.product_name }} · 全部体验问题</h2>
        <button
          v-for="issue in side.top_issues"
          :key="issue.id"
          class="issue-row"
          type="button"
          @click="
            router.push({
              path: '/issues',
              query: {
                product_id: side.product_id,
                category: issue.category,
                search: issue.name,
                source_id: filters.source_id,
                start_date: filters.start_date,
                end_date: filters.end_date,
                from: 'comparison',
              },
            })
          "
        >
          <span>{{ issue.name }}</span
          ><strong>{{ issue.feedback_count }}</strong
          ><small>{{ issue.severity }}</small></button
        ><el-empty v-if="!side.top_issues.length" description="暂无明确问题" />
      </article>
    </section>
  </div>
</template>

<style scoped>
.eyebrow {
  margin: 0 0 6px;
  color: var(--pvi-blue);
  font-size: 12px;
  letter-spacing: 0.18em;
}
.tech-panel {
  padding: 18px;
  background: var(--pvi-card);
  border: 1px solid var(--pvi-border);
  border-radius: 14px;
}
.compare-filters,
.product-selectors,
.panel-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}
.compare-filters {
  flex-wrap: wrap;
}
.taxonomy-filters {
  display: grid;
  grid-template-columns: minmax(180px, 240px) minmax(260px, 1fr) auto;
  align-items: center;
  gap: 12px;
  width: 100%;
  flex-basis: 100%;
}
.filter-hint {
  color: var(--pvi-muted);
  font-size: 12px;
  white-space: nowrap;
}
.product-selectors .el-select {
  width: 190px;
}
.product-selectors span {
  color: var(--pvi-blue);
  font-weight: 800;
}
.notice {
  margin: 14px 0;
}
.side-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 20px;
  margin: 22px 0 28px;
}
.product-side h2,
.issue-grid h2 {
  margin: 0 0 22px;
}
.product-side {
  min-height: 158px;
}
.side-metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.side-metrics span {
  color: var(--pvi-muted);
  font-size: 12px;
}
.side-metrics strong {
  display: block;
  margin-top: 8px;
  color: var(--pvi-text);
  font-size: 25px;
}
.side-metrics small {
  display: block;
  margin-top: 4px;
}
.comparison-summary {
  margin-bottom: 16px;
}
.comparison-summary p {
  line-height: 1.8;
}
.comparison-summary small {
  color: var(--pvi-muted);
}
.chart-section {
  margin-top: 24px;
}
.panel-heading h2 {
  margin: 0;
}
.panel-heading p {
  margin: 5px 0 0;
  color: var(--pvi-muted);
  font-size: 12px;
}
.issue-row {
  width: 100%;
  display: grid;
  grid-template-columns: 1fr auto auto;
  gap: 16px;
  padding: 17px 8px;
  line-height: 1.6;
  color: inherit;
  text-align: left;
  background: transparent;
  border: 0;
  border-bottom: 1px solid #29435c;
  cursor: pointer;
}
.issue-row strong {
  color: var(--pvi-blue);
}
.issue-row small {
  color: var(--pvi-muted);
}
@media (max-width: 1050px) {
  .compare-filters {
    align-items: stretch;
    flex-direction: column;
  }
  .taxonomy-filters {
    grid-template-columns: 1fr;
  }
  .side-metrics {
    grid-template-columns: repeat(2, 1fr);
  }
}
@media (max-width: 720px) {
  .side-grid {
    grid-template-columns: 1fr;
  }
  .product-selectors,
  .product-selectors .el-select {
    width: 100%;
  }
  .panel-heading {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
