<script setup lang="ts">
import StructuredModelPoolStatus from '@/components/StructuredModelPoolStatus.vue'
import { ElMessage } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'

import {
  getRawAnalysisProgress,
  getPagePreference,
  savePagePreference,
  startRawAnalysis,
  getProducts,
  getStructuredAggregates,
  getStructuredAnalyses,
  getStructuredBatches,
  getStructuredQuality,
  getTaxonomy,
} from '@/api'
import HighlightText from '@/components/HighlightText.vue'
import type { RawAnalysisProgress, RawAnalysisScope } from '@/api'
import type {
  Product,
  StructuredAggregates,
  StructuredAnalysisV1,
  StructuredBatch,
  StructuredQuality,
  TaxonomyDefinition,
} from '@/types/api'

const router = useRouter()
const starting = ref(false)
const scopeReady = ref(false)
const corpusProgress = ref<RawAnalysisProgress>()
let progressTimer: ReturnType<typeof setInterval> | undefined
let aggregateTimer: ReturnType<typeof setInterval> | undefined
let requestGeneration = 0
let disposed = false
let progressRequestPending = false
let aggregateRequestPending = false
let lastProgressActive = false
let resultsController: AbortController | undefined
let qualityController: AbortController | undefined
let aggregateController: AbortController | undefined
let batchesController: AbortController | undefined
let taxonomyController: AbortController | undefined
let progressController: AbortController | undefined
const loading = ref(false)
const error = ref('')
const qualityLoading = ref(false)
const qualityError = ref('')
const aggregatesLoading = ref(false)
const aggregatesError = ref('')
const batchesLoading = ref(false)
const batchesError = ref('')
const taxonomyError = ref('')
const progressLoading = ref(false)
const progressError = ref('')
const items = ref<StructuredAnalysisV1[]>([])
const count = ref(0)
const taxonomy = ref<TaxonomyDefinition>()
const products = ref<Product[]>([])
const selectedProduct = ref<number>(0)
const selectedBrand = ref<number>(0)
let scopePreferenceWrites = Promise.resolve()
const brands = computed(() =>
  [...new Map(products.value.map((product) => [product.brand.id, product.brand])).values()].sort(
    (a, b) => a.name.localeCompare(b.name, 'zh-CN'),
  ),
)
const matchingProducts = computed(() =>
  selectedBrand.value
    ? products.value.filter((product) => product.brand.id === selectedBrand.value)
    : products.value,
)
const rawScope = computed<RawAnalysisScope>(() => ({
  ...(selectedProduct.value ? { product_id: selectedProduct.value } : {}),
  ...(selectedBrand.value ? { brand_id: selectedBrand.value } : {}),
}))
const resultScope = computed(() => ({
  product: selectedProduct.value || undefined,
  brand: selectedBrand.value || undefined,
}))
const quality = ref<StructuredQuality>()
const aggregates = ref<StructuredAggregates>()
const batches = ref<StructuredBatch[]>([])
const batchCount = ref(0)
const page = ref(1)
const batchPage = ref(1)
const filters = reactive({ search: '', aspect_code: '', sentiment: '' })

const batchStatusLabels: Record<StructuredBatch['status'], string> = {
  PENDING: '排队中',
  RUNNING: '执行中',
  SUCCESS: '已成功',
  PARTIAL: '部分成功',
  FAILED: '已失败',
  CANCELLED: '已取消',
  PAUSED: '已暂停',
  BUDGET_EXCEEDED: '预算已停止',
}

function batchStatusLabel(status: StructuredBatch['status']): string {
  return batchStatusLabels[status]
}

function batchStatusType(
  status: StructuredBatch['status'],
): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'SUCCESS') return 'success'
  if (status === 'FAILED' || status === 'BUDGET_EXCEEDED') return 'danger'
  if (status === 'RUNNING' || status === 'PENDING' || status === 'PARTIAL') return 'warning'
  return 'info'
}

function isCancelled(reason: unknown): boolean {
  const candidate = reason as { code?: string; name?: string }
  return candidate?.code === 'ERR_CANCELED' || candidate?.name === 'AbortError'
}

function shouldRetry(reason: unknown): boolean {
  const status = (reason as { response?: { status?: number } })?.response?.status
  return status === undefined || status === 408 || status === 429 || status >= 500
}

function waitForRetry(delay: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer)
      const error = new Error('请求已取消')
      error.name = 'AbortError'
      reject(error)
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    }, delay)
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

async function withBoundedRetry<T>(task: () => Promise<T>, signal: AbortSignal): Promise<T> {
  const retryDelays = [100, 300]
  let lastError: unknown
  for (let attempt = 0; attempt <= retryDelays.length; attempt += 1) {
    try {
      return await task()
    } catch (reason: unknown) {
      if (isCancelled(reason) || signal.aborted) throw reason
      lastError = reason
      if (!shouldRetry(reason) || attempt === retryDelays.length) break
      await waitForRetry(retryDelays[attempt], signal)
    }
  }
  throw lastError
}

function isCurrent(generation: number, productId: number | undefined): boolean {
  return !disposed && generation === requestGeneration && selectedProduct.value === productId
}

function abortRequests(): void {
  resultsController?.abort()
  qualityController?.abort()
  aggregateController?.abort()
  batchesController?.abort()
  taxonomyController?.abort()
  progressController?.abort()
}

async function loadResults(generation = requestGeneration): Promise<void> {
  const productId = selectedProduct.value
  resultsController?.abort()
  const controller = new AbortController()
  resultsController = controller
  loading.value = true
  error.value = ''
  try {
    const response = await withBoundedRetry(
      () =>
        getStructuredAnalyses(
          { ...filters, ...resultScope.value, page: page.value, page_size: 10 },
          { signal: controller.signal, suppressGlobalError: true },
        ),
      controller.signal,
    )
    if (!isCurrent(generation, productId)) return
    items.value = response.results
    count.value = response.count
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      error.value = '分析结果加载失败，请稍后重试。'
    }
  } finally {
    if (isCurrent(generation, productId) && resultsController === controller) loading.value = false
  }
}

async function loadQuality(generation = requestGeneration): Promise<void> {
  const productId = selectedProduct.value
  qualityController?.abort()
  const controller = new AbortController()
  qualityController = controller
  qualityLoading.value = true
  qualityError.value = ''
  try {
    const result = await withBoundedRetry(
      () =>
        getStructuredQuality(resultScope.value, {
          signal: controller.signal,
          suppressGlobalError: true,
        }),
      controller.signal,
    )
    if (isCurrent(generation, productId)) quality.value = result
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      qualityError.value = '质量统计加载失败，已保留上次成功数据。'
    }
  } finally {
    if (isCurrent(generation, productId) && qualityController === controller)
      qualityLoading.value = false
  }
}

async function loadAggregates(generation = requestGeneration): Promise<void> {
  const productId = selectedProduct.value
  aggregateController?.abort()
  const controller = new AbortController()
  aggregateController = controller
  aggregatesLoading.value = true
  aggregatesError.value = ''
  try {
    const result = await withBoundedRetry(
      () =>
        getStructuredAggregates(resultScope.value, {
          signal: controller.signal,
          suppressGlobalError: true,
        }),
      controller.signal,
    )
    if (isCurrent(generation, productId)) aggregates.value = result
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      aggregatesError.value = '聚合统计加载失败，任务进度仍会继续更新。'
    }
  } finally {
    if (isCurrent(generation, productId) && aggregateController === controller) {
      aggregatesLoading.value = false
    }
  }
}

async function loadBatches(generation = requestGeneration): Promise<void> {
  const productId = selectedProduct.value
  batchesController?.abort()
  const controller = new AbortController()
  batchesController = controller
  batchesLoading.value = true
  batchesError.value = ''
  try {
    const result = await withBoundedRetry(
      () =>
        getStructuredBatches(
          { ...resultScope.value, page: batchPage.value, page_size: 10 },
          { signal: controller.signal, suppressGlobalError: true },
        ),
      controller.signal,
    )
    if (!isCurrent(generation, productId)) return
    batches.value = result.results
    batchCount.value = result.count
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      batchesError.value = '任务列表加载失败，其他模块不受影响。'
    }
  } finally {
    if (isCurrent(generation, productId) && batchesController === controller)
      batchesLoading.value = false
  }
}

async function loadTaxonomy(generation = requestGeneration): Promise<void> {
  if (taxonomy.value) return
  const productId = selectedProduct.value
  taxonomyController?.abort()
  const controller = new AbortController()
  taxonomyController = controller
  taxonomyError.value = ''
  try {
    const result = await withBoundedRetry(
      () => getTaxonomy({ signal: controller.signal, suppressGlobalError: true }),
      controller.signal,
    )
    if (isCurrent(generation, productId)) taxonomy.value = result
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      taxonomyError.value = '分类体系暂时不可用，不影响结果和任务进度。'
    }
  }
}

async function loadProgress(
  generation = requestGeneration,
  detectCompletion = false,
): Promise<void> {
  const productId = selectedProduct.value
  progressController?.abort()
  const controller = new AbortController()
  progressController = controller
  if (!detectCompletion) progressLoading.value = true
  progressError.value = ''
  try {
    const result = await withBoundedRetry(
      () =>
        getRawAnalysisProgress(rawScope.value, {
          signal: controller.signal,
          suppressGlobalError: true,
        }),
      controller.signal,
    )
    if (!isCurrent(generation, productId)) return
    const justCompleted = detectCompletion && lastProgressActive && !result.active
    corpusProgress.value = result
    lastProgressActive = result.active
    if (justCompleted) {
      await Promise.allSettled([
        loadResults(generation),
        loadQuality(generation),
        loadAggregates(generation),
        loadBatches(generation),
      ])
    }
  } catch (reason: unknown) {
    if (!isCancelled(reason) && isCurrent(generation, productId)) {
      progressError.value = '任务进度更新失败，将在下个周期自动重试。'
    }
  } finally {
    if (isCurrent(generation, productId) && progressController === controller)
      progressLoading.value = false
  }
}

async function load(): Promise<void> {
  requestGeneration += 1
  abortRequests()
  const generation = requestGeneration
  await Promise.allSettled([
    loadResults(generation),
    loadQuality(generation),
    loadAggregates(generation),
    loadBatches(generation),
    loadTaxonomy(generation),
    loadProgress(generation),
  ])
}

async function pollProgress(): Promise<void> {
  if (progressRequestPending || disposed || document.hidden || !scopeReady.value) return
  progressRequestPending = true
  try {
    await loadProgress(requestGeneration, true)
  } finally {
    progressRequestPending = false
  }
}

async function refreshAggregatesOnSchedule(): Promise<void> {
  if (aggregateRequestPending || disposed || document.hidden) return
  aggregateRequestPending = true
  try {
    await loadAggregates(requestGeneration)
  } finally {
    aggregateRequestPending = false
  }
}

async function startAnalysis(): Promise<void> {
  if (!scopeReady.value || starting.value || corpusProgress.value?.active) return
  starting.value = true
  try {
    const result = await startRawAnalysis(rawScope.value)
    ElMessage.success(
      result.queued ? `已提交 ${result.queued} 条原始数据，后台自动分析` : '当前范围已全部分析完成',
    )
    await load()
  } catch (reason: unknown) {
    const detail = reason as { response?: { data?: { error_code?: string } } }
    const code = detail.response?.data?.error_code
    ElMessage.error(
      code === 'ANALYSIS_ALREADY_RUNNING'
        ? '已有分析任务，请查看任务中心'
        : code === 'AI_NOT_CONFIGURED'
          ? '请先在 AI 配置中心启用结构化分析模型池'
          : '任务启动失败，请检查后台服务',
    )
    await loadProgress()
  } finally {
    starting.value = false
  }
}

function saveScopePreference(): void {
  if (!scopeReady.value) return
  const preference = {
    brand_id: selectedBrand.value || null,
    product_id: selectedProduct.value || null,
  }
  // Serialize rapid changes so an older response cannot overwrite the latest choice.
  scopePreferenceWrites = scopePreferenceWrites
    .then(() => savePagePreference('structured-analysis', preference))
    .catch(() => {
      ElMessage.warning('分析范围保存失败，下次可能无法恢复本次选择。')
    })
}

async function restoreScopePreference(): Promise<void> {
  try {
    const saved = await getPagePreference('structured-analysis')
    const brandId = saved.brand_id
    const productId = saved.product_id
    if (typeof brandId === 'number' && brands.value.some((brand) => brand.id === brandId)) {
      selectedBrand.value = brandId
    }
    if (
      typeof productId === 'number' &&
      matchingProducts.value.some((product) => product.id === productId)
    ) {
      selectedProduct.value = productId
    }
    if (
      (brandId != null && brandId !== selectedBrand.value) ||
      (productId != null && productId !== selectedProduct.value)
    ) {
      ElMessage.warning('上次选择的品牌或手机已不存在，已恢复到可用范围，请确认后开始分析。')
    }
  } catch {
    ElMessage.warning('未能读取上次分析范围，请确认本次选择。')
  }
}

async function changeProduct(): Promise<void> {
  saveScopePreference()
  page.value = 1
  batchPage.value = 1
  lastProgressActive = false
  corpusProgress.value = undefined
  await load()
}

async function changeBrand(): Promise<void> {
  selectedProduct.value = 0
  await changeProduct()
}

async function applyResultFilters(): Promise<void> {
  page.value = 1
  await loadResults()
}

function startRefreshTimers(): void {
  progressTimer ||= setInterval(() => void pollProgress(), 5000)
  aggregateTimer ||= setInterval(() => void refreshAggregatesOnSchedule(), 60_000)
}

function stopRefreshTimers(): void {
  if (progressTimer) clearInterval(progressTimer)
  if (aggregateTimer) clearInterval(aggregateTimer)
  progressTimer = undefined
  aggregateTimer = undefined
}

defineExpose({ changeProduct, selectedProduct, changeBrand, selectedBrand, startAnalysis })

onMounted(async () => {
  try {
    const all: Product[] = []
    let pageNumber = 1
    while (true) {
      const response = await getProducts({ page: pageNumber, page_size: 100 })
      all.push(...response.results)
      if (!response.next || !response.results.length) break
      pageNumber += 1
    }
    products.value = all
    await restoreScopePreference()
    if (disposed) return
    scopeReady.value = true
  } catch {
    ElMessage.warning('产品列表加载失败')
  }
  if (disposed) return
  await load()
  if (!disposed) startRefreshTimers()
})
onUnmounted(() => {
  disposed = true
  stopRefreshTimers()
  abortRequests()
})
</script>

<template>
  <section class="page-stack">
    <header class="page-header">
      <div>
        <h1>AI 结构化分析</h1>
        <p>所有正式入库的原始记录直接交给 AI 分析。已分析过的自动跳过，未完成的下次继续。</p>
      </div>
    </header>
    <el-card shadow="never" v-loading="progressLoading">
      <div class="start-heading">
        <strong>选择分析范围</strong>
        <el-button link type="primary" @click="router.push('/ai-tasks')">任务中心</el-button>
      </div>
      <div class="start-filters">
        <el-select
          v-model="selectedBrand"
          filterable
          placeholder="全部品牌"
          :disabled="!scopeReady || starting"
          @change="changeBrand"
        >
          <el-option label="全部品牌" :value="0" />
          <el-option
            v-for="brand in brands"
            :key="brand.id"
            :label="brand.name"
            :value="brand.id"
          />
        </el-select>
        <el-select
          v-model="selectedProduct"
          filterable
          placeholder="搜索手机型号"
          :disabled="!scopeReady || starting"
          @change="changeProduct"
        >
          <el-option label="全部手机" :value="0" />
          <el-option
            v-for="product in matchingProducts"
            :key="product.id"
            :label="product.name"
            :value="product.id"
          />
        </el-select>
        <el-button
          type="primary"
          :loading="starting"
          :disabled="
            !scopeReady ||
            !corpusProgress ||
            corpusProgress.active ||
            corpusProgress.remaining === 0
          "
          @click="startAnalysis"
        >
          开始分析
        </el-button>
      </div>
      <p class="scope-hint">
        不选具体型号即分析当前品牌的全部手机；全部品牌 + 全部手机即分析全部原始数据。
      </p>
      <el-alert v-if="progressError" :title="progressError" type="warning" :closable="false">
        <el-button text @click="loadProgress()">重试</el-button>
      </el-alert>
      <template v-if="corpusProgress">
        <div class="coverage-grid">
          <div>
            <span>原始数据</span><strong>{{ corpusProgress.total.toLocaleString() }}</strong>
          </div>
          <div>
            <span>已分析</span><strong>{{ corpusProgress.ai_completed.toLocaleString() }}</strong>
          </div>
          <div>
            <span>待分析</span><strong>{{ corpusProgress.remaining.toLocaleString() }}</strong>
          </div>
        </div>
        <el-progress
          :percentage="
            corpusProgress.total
              ? Math.round((corpusProgress.ai_completed / corpusProgress.total) * 100)
              : 100
          "
        />
        <p v-if="corpusProgress.active">
          已有分析任务 · 当前范围 {{ corpusProgress.running }} 条处理中、{{ corpusProgress.queued }}
          条排队。可在任务中心暂停或查看详情。
        </p>
        <p v-else-if="corpusProgress.remaining === 0">当前范围已全部完成。</p>
        <p v-if="corpusProgress.unassigned_count">
          另有
          {{ corpusProgress.unassigned_count }} 条待确认机型的暂存记录，尚未进入正式原始数据表。
        </p>
        <p v-if="corpusProgress.failed_pending">
          其中 {{ corpusProgress.failed_pending }} 条曾分析失败，仍计入待分析，下次开始时会重试。
        </p>
      </template>
    </el-card>
    <details class="analysis-details">
      <summary>分析结果、模型状态与任务详情</summary>
      <StructuredModelPoolStatus />
      <el-alert
        v-if="qualityError"
        :title="qualityError"
        type="warning"
        show-icon
        :closable="false"
      >
        <el-button text @click="loadQuality()">重试质量统计</el-button>
      </el-alert>
      <div v-loading="qualityLoading" class="metric-grid">
        <el-card shadow="never"
          ><span>AI 已分析量</span><strong>{{ corpusProgress?.ai_completed || 0 }}</strong></el-card
        >
        <el-card shadow="never"
          ><span>成功分析量</span><strong>{{ quality?.successful_runs || 0 }}</strong></el-card
        >
        <el-card shadow="never"
          ><span>Schema 合法率</span
          ><strong>{{
            quality?.schema_valid_rate == null
              ? '尚无数据'
              : (quality.schema_valid_rate * 100).toFixed(1) + '%'
          }}</strong></el-card
        >
        <el-card shadow="never"
          ><span>待人工处理</span><strong>{{ quality?.review_required ?? 0 }}</strong
          ><router-link :to="{ name: 'manual-analysis' }">查看人工处理列表</router-link></el-card
        >
        <el-card shadow="never"
          ><span>明确问题/观点</span><strong>{{ aggregates?.opinion_count || 0 }}</strong></el-card
        >
        <el-card shadow="never"
          ><span>分析失败量</span
          ><strong>{{
            (quality?.total_runs || 0) - (quality?.successful_runs || 0)
          }}</strong></el-card
        >
      </div>
      <el-card shadow="never">
        <div class="filters">
          <el-input
            v-model="filters.search"
            clearable
            placeholder="搜索原文、摘要或证据"
            @keyup.enter="applyResultFilters"
          />
          <el-select v-model="filters.aspect_code" clearable placeholder="一级分类">
            <el-option
              v-for="tag in taxonomy?.domains"
              :key="tag.tag_id"
              :label="`${tag.name} (${tag.tag_id})`"
              :value="tag.tag_id"
            />
          </el-select>
          <el-select v-model="filters.sentiment" clearable placeholder="情感">
            <el-option
              v-for="value in ['POSITIVE', 'NEUTRAL', 'NEGATIVE', 'MIXED', 'UNKNOWN']"
              :key="value"
              :value="value"
            />
          </el-select>
          <el-button type="primary" @click="applyResultFilters">查询</el-button>
        </div>
      </el-card>
      <el-alert
        v-if="taxonomyError"
        :title="taxonomyError"
        type="warning"
        show-icon
        :closable="false"
      >
        <el-button text @click="loadTaxonomy()">重试分类体系</el-button>
      </el-alert>
      <el-alert v-if="error" :title="error" type="error" show-icon
        ><el-button text @click="load">重试</el-button></el-alert
      >
      <div v-loading="loading" class="analysis-list">
        <el-empty
          v-if="!loading && !error && !items.length"
          description="暂无结构化分析结果，请点击开始分析"
        />
        <el-card v-for="item in items" :key="item.id" class="analysis-card" shadow="hover">
          <template #header>
            <div class="card-title">
              <a
                v-if="item.source_url"
                class="original-post-link"
                :href="item.source_url"
                target="_blank"
                rel="noopener noreferrer"
                :title="`打开原始帖子：${item.original_title || item.content}`"
                >{{ item.original_title || `反馈 #${item.content}` }} ↗</a
              >
              <strong v-else :title="'未采集到原帖链接'">{{
                item.original_title || `反馈 #${item.content}`
              }}</strong>
              ><span> {{ item.product_name }} · {{ item.source_name }}</span>
            </div>
          </template>
          <p class="original">{{ item.original_content }}</p>
          <p class="summary">AI 摘要：{{ item.summary || '—' }}</p>
          <el-tag v-if="item.analysis_mode === 'VISION'" type="warning">
            图片辅助分析 · {{ item.vision_image_count || 0 }} 张 · {{ item.review_required ? '待审核' : '已审核' }}
            {{ item.vision_reason === 'PARTIAL_IMAGES' ? '（部分图片可用）' : '' }}
          </el-tag>
          <el-tag v-else-if="item.analysis_mode === 'TEXT_FALLBACK'" type="info">
            有图 · 仅文本分析
          </el-tag>
          <div class="opinions">
            <div v-for="aspect in item.aspects" :key="aspect.id" class="opinion">
              <div>
                <el-tag>{{ aspect.aspect_code }}</el-tag
                ><el-tag effect="plain">{{ aspect.topic_code }}</el-tag
                ><el-tag
                  :type="
                    aspect.sentiment === 'NEGATIVE'
                      ? 'danger'
                      : aspect.sentiment === 'POSITIVE'
                        ? 'success'
                        : 'info'
                  "
                  >{{ aspect.sentiment }}</el-tag
                ><el-tag type="warning" effect="plain">{{ aspect.severity }}</el-tag>
              </div>
              <p>
                <strong>证据：</strong
                ><HighlightText
                  :text="item.analysis_text ?? item.original_content"
                  :keyword="aspect.evidence_text"
                />
              </p>
              <small
                >置信度 {{ Number(aspect.confidence).toFixed(2) }} · {{ aspect.intent }} ·
                {{ aspect.issue_type }}</small
              >
            </div>
            <el-empty
              v-if="!item.aspects.length"
              :image-size="48"
              :description="item.analysis_mode === 'VISION' ? '无可核验的文本观点，图片观察见摘要' : '无相关观点'"
            />
          </div>
          <footer>
            <span
              >{{ item.provider }} / {{ item.model }} · {{ item.prompt_version }} · Schema
              {{ item.schema_version }}</span
            >
          </footer>
        </el-card>
      </div>
      <el-pagination
        v-model:current-page="page"
        :page-size="10"
        :total="count"
        layout="prev, pager, next, total"
        @current-change="loadResults"
      />
      <el-alert
        v-if="aggregatesError"
        :title="aggregatesError"
        type="warning"
        show-icon
        :closable="false"
      >
        <el-button text @click="loadAggregates()">重试聚合统计</el-button>
      </el-alert>
      <el-card v-loading="aggregatesLoading" shadow="never">
        <template #header><strong>高频问题与分类</strong></template>
        <div class="ranking">
          <el-tag v-for="item in aggregates?.high_frequency_clusters || []" :key="item.topic_code">
            {{ item.topic_code }} · {{ item.count }}
          </el-tag>
          <el-empty
            v-if="!aggregates?.high_frequency_clusters.length"
            :image-size="48"
            description="暂无聚合结果"
          />
        </div>
      </el-card>
      <el-card v-loading="batchesLoading" shadow="never">
        <template #header><strong>最近分析任务</strong></template>
        <el-alert
          v-if="batchesError"
          :title="batchesError"
          type="warning"
          show-icon
          :closable="false"
        >
          <el-button text @click="loadBatches()">重试任务列表</el-button>
        </el-alert>
        <el-table :data="batches" empty-text="暂无自动分析任务">
          <el-table-column prop="id" label="任务 ID" width="90" />
          <el-table-column prop="product_name" label="产品" />
          <el-table-column label="状态" width="120">
            <template #default="{ row }">
              <el-tag :type="batchStatusType(row.status)">{{
                batchStatusLabel(row.status)
              }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="进度"
            ><template #default="{ row }"
              >{{ row.success_count + row.failed_count + row.skipped_count }} /
              {{ row.requested_count }}</template
            ></el-table-column
          >
          <el-table-column prop="success_count" label="成功" width="85" />
          <el-table-column prop="failed_count" label="失败" width="85" />
          <el-table-column label="失败原因" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">{{
              row.error_message || (row.failed_count ? '在任务中心查看失败帖子' : '—')
            }}</template>
          </el-table-column>
          <el-table-column prop="total_tokens" label="Token" width="100" />
        </el-table>
        <el-pagination
          v-model:current-page="batchPage"
          :page-size="10"
          :total="batchCount"
          layout="prev, pager, next, total"
          @current-change="loadBatches"
        />
      </el-card>
    </details>
  </section>
</template>

<style scoped>
.original-post-link {
  color: #35b9f0;
  font-weight: 700;
  text-decoration: none;
}
.original-post-link:hover {
  text-decoration: underline;
}

.page-stack {
  display: grid;
  gap: 18px;
}
.start-heading {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 14px;
}
.start-filters {
  display: grid;
  grid-template-columns: minmax(140px, 1fr) minmax(180px, 2fr) auto;
  gap: 12px;
}
.scope-hint {
  color: var(--pvi-muted);
}
.coverage-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin: 22px 0;
}
.coverage-grid span,
.coverage-grid strong {
  display: block;
}
.coverage-grid span {
  color: var(--pvi-muted);
}
.coverage-grid strong {
  font-size: 28px;
  margin-top: 8px;
}
.analysis-details {
  display: grid;
  gap: 18px;
}
.analysis-details > summary {
  cursor: pointer;
  padding: 14px 0;
}
.analysis-details[open] > :not(summary) {
  margin-bottom: 14px;
}
@media (max-width: 760px) {
  .start-filters {
    grid-template-columns: 1fr;
  }
}
.page-header,
.card-title,
footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.page-header h1 {
  margin: 0;
}
.page-header p {
  margin: 6px 0 0;
  color: var(--pvi-muted);
}
.metric-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.metric-grid span,
.metric-grid strong {
  display: block;
}
.metric-grid span {
  color: var(--pvi-muted);
}
.metric-grid strong {
  margin-top: 8px;
  font-size: 28px;
}
.filters {
  display: grid;
  grid-template-columns: minmax(240px, 2fr) repeat(3, minmax(140px, 1fr)) auto;
  gap: 12px;
}
.analysis-list {
  min-height: 180px;
  display: grid;
  gap: 14px;
}
.analysis-card {
  border-radius: 12px;
}
.card-title span,
footer,
small {
  color: var(--pvi-muted);
}
.original {
  white-space: pre-wrap;
}
.summary {
  padding: 10px 12px;
  color: var(--pvi-text);
  background: var(--el-fill-color-light);
  border: 1px solid var(--pvi-border);
  border-radius: 8px;
}
.opinions {
  display: grid;
  gap: 10px;
}
.opinion {
  padding: 12px;
  color: var(--pvi-text);
  background: var(--el-fill-color-light);
  border: 1px solid var(--pvi-border);
  border-radius: 9px;
}
.opinion > div {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.opinion p {
  margin: 10px 0;
}
footer {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--pvi-border);
}
.json-editor {
  margin: 14px 0;
}
.count {
  text-align: center;
  color: var(--pvi-muted);
}
.ranking {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
@media (max-width: 900px) {
  .filters {
    grid-template-columns: 1fr;
  }
  .page-header,
  .card-title,
  footer {
    align-items: flex-start;
    flex-direction: column;
  }
  .metric-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
