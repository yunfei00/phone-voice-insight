<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { EChartsOption } from 'echarts'
import { getCommunicationDashboard, getProducts } from '@/api'
import TechChart from '@/components/TechChart.vue'

type DatePreset = 'all' | '7' | '30' | '90' | 'custom'
const dateStorageKey = 'phone-voice.communication.date-filter'
function rollingDates(days: number): [string, string] {
  const end = new Date()
  const start = new Date(end)
  start.setDate(end.getDate() - days + 1)
  const format = (value: Date) =>
    [
      value.getFullYear(),
      String(value.getMonth() + 1).padStart(2, '0'),
      String(value.getDate()).padStart(2, '0'),
    ].join('-')
  return [format(start), format(end)]
}
const datePreset = ref<DatePreset>('30')
const dateRange = ref<[string, string]>(rollingDates(30))
const customStart = ref(dateRange.value[0])
const customEnd = ref(dateRange.value[1])

function isCalendarDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const date = new Date(`${value}T00:00:00Z`)
  return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === value
}

const invalidCustomRange = computed(
  () =>
    datePreset.value === 'custom' &&
    (!isCalendarDate(customStart.value) ||
      !isCalendarDate(customEnd.value) ||
      customStart.value > customEnd.value),
)
function saveDateFilter() {
  try {
    localStorage.setItem(
      dateStorageKey,
      JSON.stringify({ preset: datePreset.value, range: dateRange.value }),
    )
  } catch {
    /* storage optional */
  }
}
function changeDatePreset(value: DatePreset) {
  datePreset.value = value
  if (value !== 'custom' && value !== 'all') dateRange.value = rollingDates(Number(value))
  customStart.value = dateRange.value[0]
  customEnd.value = dateRange.value[1]
  saveDateFilter()
  void load()
}

function applyCustomDates() {
  if (invalidCustomRange.value) return
  const next: [string, string] = [customStart.value, customEnd.value]
  if (next[0] === dateRange.value[0] && next[1] === dateRange.value[1]) return
  dateRange.value = next
  saveDateFilter()
  void load()
}
const loading = ref(false)
const error = ref('')
const data = ref<Awaited<ReturnType<typeof getCommunicationDashboard>> | null>(null)
const selected = ref('')
const evidenceLoading = ref(false)
const evidenceError = ref('')
type EvidenceItem = Awaited<
  ReturnType<typeof getCommunicationDashboard>
>['evidence']['results'][number]
const evidenceItems = ref<EvidenceItem[]>([])
const evidencePage = ref(1)
const evidencePageSize = ref(20)
const evidenceTotal = ref(0)
const evidenceTotalPages = ref(0)
let evidenceVersion = 0
async function loadEvidence(page = evidencePage.value, pageSize = evidencePageSize.value) {
  evidencePage.value = page
  evidencePageSize.value = pageSize
  const version = ++evidenceVersion
  evidenceLoading.value = true
  evidenceError.value = ''
  try {
    const result = await getCommunicationDashboard(
      productId.value,
      selected.value,
      datePreset.value === 'all' ? undefined : dateRange.value[0],
      datePreset.value === 'all' ? undefined : dateRange.value[1],
      page,
      pageSize,
    )
    if (version === evidenceVersion) {
      evidenceItems.value = result.evidence.results
      evidenceTotal.value = result.evidence.count
      evidenceTotalPages.value = result.evidence.total_pages
    }
  } catch (reason) {
    if (version === evidenceVersion) {
      evidenceError.value = reason instanceof Error ? reason.message : '通信问题证据加载失败'
      evidenceItems.value = []
      evidenceTotal.value = 0
      evidenceTotalPages.value = 0
    }
  } finally {
    if (version === evidenceVersion) evidenceLoading.value = false
  }
}
function onChartClick(params: unknown) {
  const index = (params as { dataIndex?: number })?.dataIndex
  if (typeof index === 'number' && categories.value[index]) {
    selectCategory(categories.value[index].topic_code)
  }
}

const storageKey = 'phone-voice.communication.product'
const productId = ref<number | undefined>()
const products = ref<Array<{ id: number; name: string }>>([])
let requestVersion = 0
function selectCategory(code: string) {
  selected.value = code
  void loadEvidence(1, evidencePageSize.value)
}
function changeEvidencePage(page: number) {
  void loadEvidence(page, evidencePageSize.value)
}
function changeEvidencePageSize(pageSize: number) {
  void loadEvidence(1, pageSize)
}
async function changeProduct(value: number | undefined) {
  productId.value = value || undefined
  selected.value = ''
  try {
    if (productId.value) localStorage.setItem(storageKey, String(productId.value))
    else localStorage.removeItem(storageKey)
  } catch {
    /* optional storage */
  }
  await load()
}
const names: Record<string, string> = {
  'NET.CELLULAR': '蜂窝信号',
  'NET.WIFI_BLUETOOTH': 'Wi-Fi与蓝牙',
  'NET.LOCATION': '定位导航',
  'NET.CALL': '通话连接',
  'NET.ELEVATOR': '电梯场景',
  'NET.BASEMENT': '地下停车场',
  'NET.METRO': '地铁隧道',
  'NET.WEAK_SIGNAL': '弱信号与无服务',
  'NET.DATA_INTERRUPTION': '移动数据断流',
  'NET.HANDOVER': '网络切换',
  'NET.NAVIGATION': '导航体验',
  'NET.CALL_DROP': '掉话与呼叫失败',
  'NET.VOLTE': 'VoLTE与VoWiFi',
  'NET.WIFI': 'Wi-Fi连接',
  'NET.BLUETOOTH': '蓝牙连接',
  'NET.DUAL_SIM': '双卡与运营商',
}
const label = (code: string) => names[code] || code
const categories = computed(() => data.value?.categories ?? [])
const evidence = computed(() => evidenceItems.value)
const chartHeight = computed(() => `${Math.max(440, categories.value.length * 42 + 100)}px`)
const chart = computed<EChartsOption>(() => ({
  tooltip: {
    trigger: 'axis',
    valueFormatter: (value: number | string) => `${value} 条`,
  },
  grid: { left: 142, right: 72, top: 18, bottom: 28, containLabel: true },
  xAxis: {
    type: 'value',
    minInterval: 1,
    axisLabel: { color: '#96adc6' },
  },
  yAxis: {
    type: 'category',
    inverse: true,
    data: categories.value.map((item) => label(item.topic_code)),
    axisLabel: { color: '#edf5ff', width: 126, overflow: 'truncate' },
  },
  series: [
    {
      type: 'bar',
      barMaxWidth: 22,
      label: { show: true, position: 'right', color: '#c9d9e8', formatter: '{c} 条' },
      itemStyle: { color: '#35b9f0', borderRadius: [0, 6, 6, 0] },
      data: categories.value.map((item) => item.count),
    },
  ],
}))
async function load() {
  const version = ++requestVersion
  loading.value = true
  error.value = ''
  try {
    const response = await getCommunicationDashboard(
      productId.value,
      undefined,
      datePreset.value === 'all' ? undefined : dateRange.value[0],
      datePreset.value === 'all' ? undefined : dateRange.value[1],
      1,
      evidencePageSize.value,
    )
    if (version === requestVersion) {
      data.value = response
      evidencePage.value = 1
      if (!selected.value) {
        ++evidenceVersion
        evidenceItems.value = response.evidence.results
        evidenceTotal.value = response.evidence.count
        evidenceTotalPages.value = response.evidence.total_pages
        evidenceLoading.value = false
      } else {
        void loadEvidence(1, evidencePageSize.value)
      }
    }
  } catch (reason) {
    if (version === requestVersion) {
      error.value = reason instanceof Error ? reason.message : '通信数据加载失败'
      data.value = null
      evidenceItems.value = []
    }
  } finally {
    if (version === requestVersion) loading.value = false
  }
}
onMounted(async () => {
  try {
    const stored = JSON.parse(localStorage.getItem(dateStorageKey) || 'null') as {
      preset?: DatePreset
      range?: string[]
    } | null
    if (stored && ['all', '7', '30', '90', 'custom'].includes(stored.preset || '')) {
      datePreset.value = stored.preset!
      if (stored.preset === 'custom') {
        const range = stored.range
        if (range?.length === 2 && range.every(isCalendarDate) && range[0] <= range[1]) {
          dateRange.value = [range[0], range[1]]
        } else {
          datePreset.value = '30'
        }
      } else if (stored.preset !== 'all') {
        dateRange.value = rollingDates(Number(stored.preset))
      }
      customStart.value = dateRange.value[0]
      customEnd.value = dateRange.value[1]
    }
  } catch {
    /* ignore invalid preference */
  }
  try {
    const stored = localStorage.getItem(storageKey)
    const parsed = stored ? Number(stored) : undefined
    if (parsed && Number.isSafeInteger(parsed) && parsed > 0) productId.value = parsed
  } catch {
    /* optional storage */
  }
  try {
    const response = await getProducts({ page_size: 100, is_active: true, show_in_dashboard: true })
    products.value = response.results.map((item) => ({ id: item.id, name: item.name }))
    if (productId.value && !products.value.some((item) => item.id === productId.value)) {
      productId.value = undefined
      try {
        localStorage.removeItem(storageKey)
      } catch {
        /* optional storage */
      }
    }
  } catch {
    /* dashboard remains usable */
  }
  await load()
})
</script>

<template>
  <div class="communication-dashboard">
    <header class="communication-hero">
      <div>
        <p>PHONE VOICE INTELLIGENCE · COMMUNICATION</p>
        <h1>通信智能看板</h1>
        <span>通信场景 · 网络质量 · 用户问题洞察</span>
      </div>
      <div class="communication-actions">
        <el-select
          :model-value="productId"
          placeholder="全部关注产品"
          clearable
          filterable
          style="width: 220px"
          aria-label="选择手机产品"
          @change="changeProduct"
        >
          <el-option label="全部关注产品" :value="0" />
          <el-option v-for="item in products" :key="item.id" :label="item.name" :value="item.id" />
        </el-select>
        <el-select
          :model-value="datePreset"
          aria-label="时间范围"
          style="width: 130px"
          @change="changeDatePreset"
        >
          <el-option label="全部时间" value="all" />
          <el-option label="近7天" value="7" />
          <el-option label="近30天" value="30" />
          <el-option label="近90天" value="90" />
          <el-option label="自定义" value="custom" />
        </el-select>
        <div v-if="datePreset === 'custom'" class="communication-custom-range">
          <el-date-picker
            v-model="customStart"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="开始日期"
            aria-label="开始日期"
            :clearable="false"
            @change="applyCustomDates"
          />
          <span>至</span>
          <el-date-picker
            v-model="customEnd"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="截止日期（默认今天）"
            aria-label="截止日期"
            :clearable="false"
            @change="applyCustomDates"
          />
          <span v-if="invalidCustomRange" class="communication-date-error" role="alert">
            请选择有效日期，开始日期不能晚于截止日期
          </span>
        </div>
        <el-button type="primary" :loading="loading" :disabled="invalidCustomRange" @click="load"
          >刷新数据</el-button
        >
      </div>
    </header>
    <el-alert v-if="error" type="error" :title="error" show-icon :closable="false" />
    <el-alert
      type="info"
      :closable="false"
      :title="
        data?.disclaimer || '仅统计已完成并审核通过的通信结构化分析；新标签需重新分析历史数据。'
      "
    />
    <section class="communication-metrics">
      <article>
        <span>通信相关反馈</span><strong>{{ data?.content_count ?? 0 }}</strong>
      </article>
      <article>
        <span>通信负面反馈</span><strong>{{ data?.negative_content_count ?? 0 }}</strong>
      </article>
      <article>
        <span>负面反馈占比</span
        ><strong>{{
          data?.content_count
            ? ((data.negative_content_count / data.content_count) * 100).toFixed(1) + '%'
            : '—'
        }}</strong>
      </article>
      <article>
        <span>当前最多问题</span
        ><button
          v-if="categories.length"
          class="communication-link"
          @click="selectCategory(categories[0].topic_code)"
        >
          {{ label(categories[0].topic_code) }}</button
        ><strong v-else>暂无数据</strong>
      </article>
    </section>
    <section class="communication-panel">
      <h2>全量通信 TOP 问题子类</h2>
      <p>按独立原始反馈去重统计，非分页抽样</p>
      <TechChart
        :option="chart"
        :loading="loading"
        :empty="!categories.length"
        :height="chartHeight"
        @chart-click="onChartClick"
      />
      <div class="communication-tags">
        <el-button :type="!selected ? 'primary' : 'default'" @click="selectCategory('')"
          >全部通信问题</el-button
        >
        <el-button
          v-for="item in categories"
          :key="item.topic_code"
          :type="selected === item.topic_code ? 'primary' : 'default'"
          @click="selectCategory(item.topic_code)"
          >{{ label(item.topic_code) }} · {{ item.count }}</el-button
        >
      </div>
    </section>
    <section class="communication-panel">
      <h2>近期通信问题证据{{ selected ? ' · ' + label(selected) : '' }}</h2>
      <p v-if="evidenceLoading" class="communication-evidence-status">
        正在更新当前分类的反馈证据…
      </p>
      <el-alert v-if="evidenceError" type="error" :title="evidenceError" :closable="false" />
      <el-empty
        v-else-if="!evidenceLoading && !evidence.length"
        description="当前范围暂无通信问题证据"
      />
      <div v-for="(item, index) in evidence" :key="index" class="communication-evidence">
        <div>
          <strong>{{ item.analysis__content__product__name }} · {{ label(item.topic_code) }}</strong
          ><span>{{ item.severity }}</span>
        </div>
        <p>{{ item.evidence_text }}</p>
        <a
          v-if="item.analysis__content__source_url"
          :href="item.analysis__content__source_url"
          target="_blank"
          rel="noopener noreferrer"
          >查看原帖</a
        >
      </div>
      <div v-if="evidenceTotal" class="communication-pagination">
        <span>共 {{ evidenceTotal }} 条证据</span>
        <el-pagination
          :current-page="evidencePage"
          :page-size="evidencePageSize"
          :page-sizes="[20, 50, 100]"
          :total="evidenceTotal"
          layout="total, sizes, prev, pager, next, jumper"
          background
          @current-change="changeEvidencePage"
          @size-change="changeEvidencePageSize"
        />
      </div>
    </section>
  </div>
</template>

<style scoped>
.communication-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.communication-custom-range {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.communication-custom-range :deep(.el-date-editor) {
  width: 150px;
}
.communication-hero .communication-date-error {
  color: var(--el-color-danger);
  font-size: 12px;
}
.communication-link {
  border: 0;
  background: none;
  padding: 0;
  color: #35b9f0;
  font: inherit;
  font-size: 22px;
  font-weight: 700;
  cursor: pointer;
  text-align: left;
}
.communication-link:hover {
  text-decoration: underline;
}
.communication-evidence-status {
  color: #96adc6;
}
.communication-dashboard {
  color: #edf5ff;
  display: grid;
  gap: 20px;
}
.communication-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 28px;
  border: 1px solid #29435c;
  border-radius: 16px;
  background: linear-gradient(110deg, #12283f, #0a192a);
}
.communication-hero p {
  color: #35b9f0;
  letter-spacing: 2px;
  font-size: 12px;
}
.communication-hero h1 {
  font-size: 30px;
  margin: 10px 0;
}
.communication-hero span,
.communication-panel > p {
  color: #96adc6;
}
.communication-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.communication-metrics article,
.communication-panel {
  background: #12283f;
  border: 1px solid #29435c;
  border-radius: 14px;
  padding: 22px;
}
.communication-metrics article {
  display: grid;
  gap: 16px;
}
.communication-metrics span {
  color: #96adc6;
}
.communication-metrics strong {
  color: #35b9f0;
  font-size: 28px;
}
.communication-panel h2 {
  font-size: 19px;
  margin: 0 0 10px;
}
.communication-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 16px;
}
.communication-tags :deep(.el-button) {
  max-width: 100%;
  white-space: normal;
  height: auto;
  min-height: 32px;
  line-height: 1.45;
  padding: 7px 11px;
}
.communication-tags :deep(.el-button) {
  margin: 0;
}
.communication-evidence {
  padding: 15px 0;
  border-top: 1px solid #29435c;
}
.communication-evidence > div {
  display: flex;
  justify-content: space-between;
  gap: 12px;
}
.communication-evidence p {
  color: #c7d9e9;
}
.communication-evidence a {
  color: #35b9f0;
}
.communication-pagination {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
@media (max-width: 850px) {
  .communication-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .communication-hero {
    flex-wrap: wrap;
    gap: 16px;
  }
}
</style>
