<script setup lang="ts">
withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'

import {
  getCollectionTargets,
  controlCollectionTask,
  createHistoricalBackfill,
  getProducts,
  getSources,
  createSourceTarget,
  recoverStaleCollectionTask,
  stopCollectionTask,
  createCollectionTask,
  runCollectionTask,
  getCollectionTasks,
  saveCollectionSchedule,
  startSmartCollection,
  startFullCollection,
  startIncrementalCollection,
  testSharedSourceTarget,
  updateSourceTarget,
} from '@/api'
import CollectionVerificationError from '@/components/CollectionVerificationError.vue'
import { useAuthStore } from '@/stores/auth'
import { failedThreads } from '@/utils/collectionErrors'
import type {
  CollectionStatus,
  CollectionTargetState,
  CollectionTask,
  Product,
  DataSource,
  SourceTarget,
} from '@/types/api'

const auth = useAuthStore()
const targets = ref<CollectionTargetState[]>([])
const products = ref<Product[]>([])
const sources = ref<DataSource[]>([])
const sharedEntries = computed(() =>
  sources.value.flatMap((source) => source.targets || []).filter((entry) => entry.product === null),
)
const sharedRows = computed(() =>
  sharedEntries.value.map((entry) => ({
    entry,
    state: targets.value.find((target) => target.source_target === entry.id),
  })),
)
const sharedBusy = ref<number | null>(null)
const sharedEdit = ref<SourceTarget | null>(null)
const sharedEditVisible = ref(false)
const sharedForm = reactive({ start: '', end: '', sort: 'dateline', priorities: '', interval: 3 })
const testResult = ref<Awaited<ReturnType<typeof testSharedSourceTarget>> | null>(null)
const testVisible = ref(false)
const testDnsStatus = computed(() => {
  const diagnostics = testResult.value?.report.network_diagnostics
  if (!diagnostics || typeof diagnostics !== 'object' || !('dns_status' in diagnostics)) {
    return '未执行'
  }
  const labels: Record<string, string> = {
    PUBLIC: '解析成功',
    DNS_ERROR: '解析失败',
    SSRF_BLOCKED: '解析到受限地址',
  }
  return labels[String(diagnostics.dns_status)] || String(diagnostics.dns_status)
})
const validationLabels = { UNVERIFIED: '待验证', VALID: '验证通过', INVALID: '验证失败' }

function openSharedEdit(entry: SourceTarget): void {
  sharedEdit.value = entry
  const config = entry.config_json || {}
  sharedForm.interval = Math.max(3, Number(config.request_interval_seconds) || 3)
  sharedForm.start = String(config.start_date || '')
  sharedForm.end = String(config.end_date || '')
  sharedForm.sort = entry.target_url.includes('filter=lastpost') ? 'lastpost' : 'dateline'
  sharedForm.priorities = Array.isArray(config.category_priority)
    ? config.category_priority.join(', ')
    : ''
  sharedEditVisible.value = true
}

async function saveSharedEdit(): Promise<void> {
  const entry = sharedEdit.value
  if (!entry) return
  if (sharedForm.start && sharedForm.end && sharedForm.start > sharedForm.end) {
    ElMessage.warning('开始日期不能晚于截止日期')
    return
  }
  if (
    !Number.isInteger(sharedForm.interval) ||
    sharedForm.interval < 3 ||
    sharedForm.interval > 60
  ) {
    ElMessage.warning('采集间隔必须为 3 至 60 秒的整数')
    return
  }
  const priorities = sharedForm.priorities.split(/[,，\s]+/).filter(Boolean)
  if (priorities.length > 20 || priorities.some((value) => !/^\d+$/.test(value))) {
    ElMessage.warning('分类 ID 必须为数字，最多 20 个')
    return
  }
  sharedBusy.value = entry.id
  try {
    const url = new URL(entry.target_url)
    const currentSort = url.searchParams.get('filter') === 'lastpost' ? 'lastpost' : 'dateline'
    const config: Record<string, unknown> = {
      ...entry.config_json,
      request_interval_seconds: sharedForm.interval,
    }
    if (sharedForm.start !== String(entry.config_json?.start_date || '')) {
      config.start_date = sharedForm.start || null
    }
    if (sharedForm.end !== String(entry.config_json?.end_date || '')) {
      config.end_date = sharedForm.end || null
    }
    const currentPriorities = Array.isArray(entry.config_json?.category_priority)
      ? entry.config_json.category_priority.map(String)
      : []
    if (JSON.stringify(priorities) !== JSON.stringify(currentPriorities)) {
      config.category_priority = priorities
    }
    if (currentSort !== sharedForm.sort) url.searchParams.set('filter', sharedForm.sort)
    await updateSourceTarget(entry.id, {
      target_url: currentSort === sharedForm.sort ? entry.target_url : url.toString(),
      config_json: config,
    })
    sharedEditVisible.value = false
    ElMessage.success('共享入口配置已保存')
    await loadTargets()
  } catch {
    ElMessage.error('保存失败，请检查日期范围或是否有运行中的任务')
  } finally {
    sharedBusy.value = null
  }
}

async function toggleSharedEntry(entry: SourceTarget): Promise<void> {
  sharedBusy.value = entry.id
  try {
    await updateSourceTarget(entry.id, { is_active: !entry.is_active })
    ElMessage.success(entry.is_active ? '已禁用入口' : '已启用入口，请先完成连接测试')
    await loadTargets()
  } catch {
    ElMessage.error('状态修改失败，请检查授权配置和运行中的任务')
  } finally {
    sharedBusy.value = null
  }
}

async function testSharedEntry(entry: SourceTarget): Promise<void> {
  sharedBusy.value = entry.id
  testResult.value = null
  try {
    testResult.value = await testSharedSourceTarget(entry.id)
    testVisible.value = true
    await loadTargets()
  } catch {
    ElMessage.error('测试未完成，请检查后端提示、来源占用或网络连接')
  } finally {
    sharedBusy.value = null
  }
}

async function startSharedEntry(
  state: CollectionTargetState,
  mode: 'smart' | 'full' | 'incremental',
): Promise<void> {
  try {
    await ElMessageBox.confirm(
      mode === 'full' || (mode === 'smart' && !state.full_verified)
        ? '确认开始配置范围内的全量采集？'
        : '确认启动采集任务？',
      '启动共享采集',
      { type: 'warning' },
    )
  } catch {
    return
  }
  sharedBusy.value = state.source_target
  try {
    const result =
      mode === 'full'
        ? await startFullCollection(state.id)
        : mode === 'incremental'
          ? await startIncrementalCollection(state.id)
          : await startSmartCollection(state.id)
    ElMessage.success(
      result.status === 'SUCCESS'
        ? `历史任务 #${result.task_id} 已完成结案，可启动增量采集`
        : `采集任务 #${result.task_id} 已提交`,
    )
    await loadTargets(true)
    startPolling()
  } catch {
    ElMessage.error('启动失败，请检查授权、验证状态及当前任务')
  } finally {
    sharedBusy.value = null
  }
}

const createDialogVisible = ref(false)
const createSubmitting = ref(false)
const createForm = reactive({
  product: undefined as number | undefined,
  source_target: undefined as number | undefined,
  pages: 2,
  target_url: '',
  target_name: '',
})
const availableEntries = computed(() =>
  sources.value.flatMap((source) =>
    (source.targets || [])
      .filter((target) => target.is_active && target.product === createForm.product)
      .map((target) => ({
        id: target.id,
        label: `${source.name} / ${target.name}`,
        status: target.validation_status,
      })),
  ),
)

const loading = ref(false)
const error = ref('')
const startingIds = ref(new Set<number>())
const scheduleDialogVisible = ref(false)
const scheduleSubmitting = ref(false)
const scheduleTarget = ref<CollectionTargetState | null>(null)
const historyVisible = ref(false)
const expandedProducts = ref<number[]>([])
const manuallyCollapsed = ref<number[]>([])
function isExpanded(target: CollectionTargetState): boolean {
  if (target.active_task) return !manuallyCollapsed.value.includes(target.product_id)
  if (target.status === 'DEGRADED' && !manuallyCollapsed.value.includes(target.product_id))
    return true
  return expandedProducts.value.includes(target.product_id)
}
function toggleExpanded(target: CollectionTargetState): void {
  const id = target.product_id
  if (isExpanded(target)) {
    expandedProducts.value = expandedProducts.value.filter((value) => value !== id)
    if (!manuallyCollapsed.value.includes(id)) manuallyCollapsed.value.push(id)
  } else {
    manuallyCollapsed.value = manuallyCollapsed.value.filter((value) => value !== id)
    if (!expandedProducts.value.includes(id)) expandedProducts.value.push(id)
  }
}
const historyTarget = ref<CollectionTargetState | null>(null)
const history = ref<CollectionTask[]>([])
const activeTasks = ref<Record<number, CollectionTask>>({})
const refreshedAt = ref('')
const historyCount = ref(0)
const historyPage = ref(1)
const historyLoading = ref(false)
const selectedTask = ref<CollectionTask | null>(null)
const finalizingTaskId = ref<number | null>(null)

function canFinalizeTarget(target: CollectionTargetState): boolean {
  return (
    auth.isAdmin &&
    !target.active_task &&
    !target.full_verified &&
    Boolean(target.last_full_task) &&
    target.last_error.startsWith('FULL_VERIFICATION_FAILED:')
  )
}

async function finalizeExceptions(target: CollectionTargetState): Promise<void> {
  const taskId = target.last_full_task
  if (!taskId || !canFinalizeTarget(target) || finalizingTaskId.value !== null) return
  try {
    await ElMessageBox.confirm(
      '保留异常帖子的编号、原帖链接和失败原因，不再重试。系统将核对列表页及已发现帖子，符合结案条件后建立全量基线。此操作不代表异常帖子已采集成功。',
      '跳过异常帖子并完成',
      { type: 'warning', confirmButtonText: '确认结案', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  finalizingTaskId.value = taskId
  try {
    const result = await startSmartCollection(target.id, taskId)
    if (result.status !== 'SUCCESS') throw new Error('任务尚未完成结案')
    ElMessage.success('全量任务已带例外完成，可正常进行增量采集')
    await loadTargets(true)
    if (historyTarget.value) await loadHistory()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '结案失败，请检查任务完整性和当前状态')
  } finally {
    finalizingTaskId.value = null
  }
}
const selectedFailedThreads = computed(() =>
  selectedTask.value
    ? failedThreads(selectedTask.value.error_message, selectedTask.value.verification_report)
    : [],
)
const backfill = ref(false)
const backfillScope = ref<'failed' | 'discrepancy' | 'selected'>('failed')
const backfillIds = ref('')
async function controlTask(id: number, action: 'pause' | 'resume') {
  try {
    await controlCollectionTask(id, action)
    ElMessage.success(action === 'pause' ? '暂停请求已提交' : '任务已重新排队')
    await loadTargets()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '任务控制失败')
  }
}
function canResumeHistory(task: CollectionTask): boolean {
  const checkpoint = task.last_checkpoint || {}
  return (
    auth.canWrite &&
    task.status === 'CANCELLED' &&
    !checkpoint.historical_backfill &&
    ['discovery', 'collection', 'retry', 'verification'].includes(String(checkpoint.phase)) &&
    Number(task.progress?.total_threads || 0) > 0
  )
}

async function resumeHistory(task: CollectionTask): Promise<void> {
  if (
    targets.value.some(
      (target) => target.source_target === task.source_target && target.active_task,
    )
  ) {
    ElMessage.warning('请先停止当前活动任务，确认已取消后再恢复历史任务')
    return
  }
  try {
    await ElMessageBox.confirm(
      '确认入口配置未变更？将保留已扫描列表及已采集记录，从此任务的检查点继续。',
      '继续历史采集',
      { type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await runCollectionTask(task.id)
    selectedTask.value = null
    ElMessage.success(`历史任务 #${task.id} 已重新排队`)
    await loadTargets(true)
    await loadHistory()
    startPolling()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '历史任务恢复失败')
  }
}

async function submitBackfill() {
  if (!selectedTask.value) return
  try {
    await createHistoricalBackfill({
      history_task_id: selectedTask.value.id,
      scope: backfillScope.value,
      thread_ids: backfillIds.value.split(/[,，\s]+/).filter(Boolean),
      limit: 20,
    })
    backfill.value = false
    ElMessage.success('历史补采已排队')
    await loadTargets()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '历史补采失败')
  }
}
const scheduleForm = reactive({ enabled: true, interval_hours: 6 })
let pollTimer: ReturnType<typeof setInterval> | undefined

const productTargets = computed(() => {
  const seen = new Set<number>()
  return [...targets.value]
    .sort((a, b) => Number(Boolean(b.active_task)) - Number(Boolean(a.active_task)))
    .filter((target) => {
      if (target.product_id == null || seen.has(target.product_id)) return false
      seen.add(target.product_id)
      return true
    })
})
const modeByProduct = reactive<Record<number, 'FULL' | 'INCREMENTAL' | 'PAGES'>>({})
const pagesByProduct = reactive<Record<number, number>>({})
const productBusy = (target: CollectionTargetState): boolean =>
  targets.value.some((item) => item.product_id === target.product_id && Boolean(item.active_task))

const hasActiveTarget = computed(() => targets.value.some((item) => Boolean(item.active_task)))
const statusType: Record<CollectionStatus, 'info' | 'primary' | 'warning' | 'success' | 'danger'> =
  {
    PENDING: 'info',
    RUNNING: 'primary',
    PAUSED: 'warning',
    SUCCESS: 'success',
    FAILED: 'danger',
    CANCELLED: 'info',
    STOPPING: 'warning',
  }
const triggerLabels: Record<CollectionTask['trigger_type'], string> = {
  MANUAL: '手工',
  SCHEDULED: '定时',
  RETRY: '重试',
  RECOVERY: '恢复',
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(new Date(value))
}

function hasFullExceptions(task: CollectionTask): boolean {
  return (
    task.status === 'SUCCESS' &&
    (task.verification_report?.verification_outcome === 'COMPLETED_WITH_EXCEPTIONS' ||
      Number(task.verification_report?.access_blocked_skipped_threads || 0) > 0)
  )
}

function baselineExceptionCount(target: CollectionTargetState): number {
  return (
    (target.full_exception_summary?.blocked_count || 0) +
    (target.full_exception_summary?.unresolved_count || 0)
  )
}

function baselineExceptionThreads(target: CollectionTargetState) {
  const summary = target.full_exception_summary
  return summary
    ? failedThreads('', {
        unresolved_thread_ids: summary.unresolved_thread_ids,
        unresolved_thread_details: [
          ...(summary.unresolved_thread_details || []),
          ...(summary.access_blocked_thread_details || []),
        ],
      })
    : []
}

function baselineText(target: CollectionTargetState): string {
  if (target.full_verified && baselineExceptionCount(target)) return '全量基线已完成（有例外）'
  if (target.full_verified) return '全量完整性验证通过'
  if (target.has_historical_data) return '已有历史数据，待完整性验证'
  return '尚未完成全量初始化'
}

function currentStatus(target: CollectionTargetState): string {
  if (target.active_task_status === 'PENDING') {
    if (activeTask(target)?.last_checkpoint?.resume_at) return '访问受限，等待补采'
    return activeTask(target)?.error_message?.includes('RECOVERY:') ? '等待恢复采集' : '等待中'
  }
  if (target.active_task_status === 'RUNNING')
    return staleTask(target) ? '心跳超时，等待恢复检查' : '采集中'
  if (target.active_task_status === 'PAUSED') return '已暂停'
  if (target.active_task_status === 'STOPPING') return '正在停止'
  if (target.status === 'DEGRADED') return '最近运行异常'
  return '空闲'
}

async function loadTargets(silent = false): Promise<void> {
  if (!silent) loading.value = true
  error.value = ''
  try {
    const [response, productResponse, sourceResponse] = await Promise.all([
      getCollectionTargets({ page_size: 100 }),
      getProducts({ page_size: 100 }),
      getSources({ page_size: 100 }),
    ])
    products.value = productResponse.results
    sources.value = sourceResponse.results
    targets.value = response.results
    const activeIds = targets.value
      .map((target) => target.active_task)
      .filter((id): id is number => id !== null)
    if (activeIds.length) {
      const activePage = await getCollectionTasks({ page_size: 100, ordering: '-created_at' })
      activeTasks.value = Object.fromEntries(
        activePage.results
          .filter((task) => activeIds.includes(task.id))
          .map((task) => [task.id, task]),
      )
    } else activeTasks.value = {}
    refreshedAt.value = new Date().toLocaleTimeString('zh-CN')
    if (silent && !targets.value.some((item) => Boolean(item.active_task))) stopPolling()
  } catch {
    error.value = '采集控制状态加载失败。'
  } finally {
    if (!silent) loading.value = false
  }
}

function activeTask(target: CollectionTargetState): CollectionTask | undefined {
  return target.active_task ? activeTasks.value[target.active_task] : undefined
}

function staleTask(target: CollectionTargetState): boolean {
  const task = activeTask(target)
  return Boolean(
    task &&
    ['RUNNING', 'PENDING'].includes(task.status) &&
    Date.now() - new Date(task.heartbeat_at || task.updated_at).getTime() > 3 * 60_000,
  )
}

const checkpointLabels: Record<string, string> = {
  incremental_total_pages: '计划扫描页数',
  incremental_thread_limit: '计划帖子上限',
  incremental_processed_threads: '已处理帖子数',
  incremental_page_threads: '当前列表页帖子数',
  fast_skipped_threads: '直接跳过的完整旧帖数',
  reused_existing: '复用已有完整记录',
  next_topic_page: '下一列表页',
  next_reply_page: '下一回复页',
  current_thread_id: '当前帖子编号',
  thread_id: '帖子编号',
  thread_url: '帖子链接',
  topic_page: '列表页',
  page: '页码',
  cursor: '续采位置',
  page_kind: '页面类型',
  topic_id: '话题编号',
  forum_id: '版块编号',
  expected_topic_pages: '预计列表总页数',
  scanned_topic_pages: '已扫描列表页数',
  expected_reply_pages: '预计回复总页数',
  reply_pages_scanned: '已扫描回复页数',
  phase: '执行阶段',
  discovered_threads: '已发现帖子数',
  product_matched_threads: '匹配产品帖子数',
  product_skipped_threads: '跳过的非目标产品帖子数',
  access_blocked_skipped_threads: '访问受限跳过数',
  access_blocked_thread_details: '访问受限帖子详情',
  accessible_scope_verified: '可访问范围严格验证',
  verification_outcome: '校验结果',
  accepted_unresolved_threads: '容错接受的待补采帖子',
  isolated_failure_limit: '单帖异常容错上限',
  pending_thread_count: '未执行帖子数',
  all_discovered_threads_accessible: '全部发现帖子均可访问',
  thread_details_success: '详情成功数',
  thread_details_failed: '详情失败数',
  reply_count_discrepancies: '回复数量差异',
  retry_count: '重试次数',
  unresolved_thread_ids: '未解决帖子编号',
  unresolved_thread_details: '未解决帖子详情',
  unresolved_pages: '未解决页码',
  completion_verified: '完整性已验证',
  verification_warnings: '验证警告',
  source_reported_reply_count: '网站显示回复数',
  collected_reply_count: '已采集回复数',
  last_error: '最近错误',
  attempts: '尝试次数',
  updated_at: '更新时间',
  start_date: '开始日期',
  end_date: '截止日期',
  disk_guard: '磁盘保护',
  overlap_window: '重叠扫描窗口',
  historical_backfill: '历史补采',
  topic_page_count_reliable: '列表总页数可靠',
  listing_data: '列表数据',
  advertised_pages: '网站显示页数',
  request_url: '请求地址',
  category_priority: '分类优先级',
  category_order: '分类顺序',
  reply_count: '回复数',
  published_at_raw: '原始发布时间',
  min_free_gib: '最小剩余空间（GiB）',
}

const checkpointValues: Record<string, string> = {
  incremental: '增量采集',
  discovery: '列表扫描',
  collection: '帖子与回复采集',
  retry: '失败重试',
  verification: '完整性校验',
  completed: '已完成',
  topic: '话题列表',
  forum: '版块列表',
  thread: '帖子详情',
}

function checkpointLabel(key: string): string {
  return checkpointLabels[key] || '其他字段（' + key + '）'
}

function localizedReport(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(localizedReport)
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        checkpointLabel(key),
        (key === 'phase' || key === 'page_kind') && typeof item === 'string'
          ? checkpointValues[item] || item
          : localizedReport(item),
      ]),
    )
  }
  if (typeof value === 'boolean') return value ? '是' : '否'
  return value
}

function formatReport(value: unknown): string {
  return JSON.stringify(localizedReport(value), null, 2)
}

function taskProgress(target: CollectionTargetState): string {
  const task = activeTask(target)
  if (!task) return target.active_task ? '正在读取任务进度…' : '无运行任务'
  if (task.status === 'PENDING' && !task.progress?.total_pages) {
    return `等待中 · ${task.waiting_reason || '等待来源调度'}`
  }
  const checkpoint = task.last_checkpoint || {}
  const location = Object.entries(checkpoint)
    .filter(
      ([key, value]) =>
        /page|thread|cursor/i.test(key) && ['string', 'number'].includes(typeof value),
    )
    .slice(0, 3)
    .map(([key, value]) => {
      const display = checkpointValues[String(value)] || value
      return `${checkpointLabel(key)}：${display}`
    })
    .join(' · ')
  return `任务 #${task.id} · 新增 ${task.new_records} · 重复 ${task.duplicate_records} · 失败 ${task.failure_count}${location ? ' · ' + location : ''}`
}

function collectionPhase(task: CollectionTask): string {
  if (task.status === 'PENDING') {
    if (task.last_checkpoint?.resume_at) return '等待自动补采'
    return task.error_message?.includes('RECOVERY:') ? '等待从检查点恢复' : '等待调度'
  }
  if (task.status === 'PAUSED') return '已暂停'
  if (task.status === 'STOPPING') return '正在停止'
  const phase = String(task.last_checkpoint?.phase || '')
  if (phase === 'incremental') return '正在执行增量采集'
  if (phase === 'discovery') return '正在扫描帖子列表'
  if (phase === 'collection') return '正在采集帖子和回复'
  if (phase === 'retry') return '正在重试失败帖子'
  if (phase === 'verification') return '正在校验采集完整性'
  if (phase === 'completed') return '采集处理已结束'
  return '正在处理采集任务'
}

function discoveryProgress(task: CollectionTask): string {
  const progress = task.progress
  const deferred =
    progress?.deferred_threads || progress?.deferred_pages
      ? ` · 待自动补采 ${progress.deferred_pages ?? 0} 页、${progress.deferred_threads ?? 0} 帖`
      : ''
  if (progress?.phase === 'incremental') {
    const pages = `已扫描 ${progress.scanned_pages} / ${progress.total_pages ?? '未知'} 页`
    const threads = `已处理 ${progress.processed_threads} 帖（上限 ${progress.total_threads}）`
    return `${pages} · ${threads} · 直接跳过旧帖 ${progress.reused_threads}`
  }
  if (progress?.total_threads && progress.phase !== 'discovery') {
    const processed = `已处理帖子 ${progress.processed_threads} / ${progress.total_threads}`
    const reused = `直接跳过旧帖 ${progress.reused_threads}`
    const blocked = `访问受限跳过 ${progress.blocked_threads ?? 0}`
    return `${processed} · ${reused} · ${blocked} · 待重试/失败 ${progress.failed_threads}${deferred}`
  }
  const checkpoint = task.last_checkpoint || {}
  const scanned = Number(checkpoint.scanned_topic_pages || 0)
  const expected = Number(checkpoint.expected_topic_pages || 0)
  return expected > 0
    ? `列表扫描 ${scanned} / ${expected} 页${deferred}`
    : `已扫描 ${scanned} 页，正在确定总数${deferred}`
}

function startPolling(): void {
  if (pollTimer) return
  pollTimer = setInterval(() => void loadTargets(true), 5000)
}

function stopPolling(): void {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = undefined
}

async function startProductCollection(target: CollectionTargetState): Promise<void> {
  if (productBusy(target)) {
    ElMessage.warning('该产品已有采集任务')
    return
  }
  const mode = modeByProduct[target.product_id] || 'PAGES'
  if (mode === 'INCREMENTAL' && !target.full_verified) {
    ElMessage.warning('请先完成全量完整性验证')
    return
  }
  try {
    await ElMessageBox.confirm(
      mode === 'PAGES'
        ? `确认执行最多 ${pagesByProduct[target.product_id] || 2} 页的测试采集？这不会建立全量基线。`
        : mode === 'FULL'
          ? '确认开始完整全量采集？'
          : '确认开始增量采集？',
      '启动采集',
      { type: 'warning' },
    )
  } catch {
    return
  }
  startingIds.value.add(target.id)
  try {
    const task = await createCollectionTask({
      source_target: target.source_target,
      task_type: mode === 'FULL' ? 'FULL' : 'INCREMENTAL',
      requested_pages: mode === 'PAGES' ? pagesByProduct[target.product_id] || 2 : undefined,
    })
    await runCollectionTask(task.id)
    ElMessage.success(`任务 #${task.id} 已启动`)
    await loadTargets(true)
    startPolling()
  } catch {
    ElMessage.error('启动失败，请检查是否存在运行中任务或采集入口状态')
  } finally {
    startingIds.value.delete(target.id)
  }
}

async function stopActive(target: CollectionTargetState): Promise<void> {
  if (!target.active_task) return
  try {
    await ElMessageBox.confirm('停止当前采集？已入库的数据将保留。', '停止采集', {
      type: 'warning',
      confirmButtonText: '停止采集',
      cancelButtonText: '返回',
    })
  } catch {
    return
  }
  try {
    const result = await stopCollectionTask(target.active_task)
    ElMessage.info(
      result.status === 'CANCELLED' ? '待执行任务已取消' : '已请求停止，等待当前采集步骤安全结束',
    )
    await loadTargets(true)
    startPolling()
  } catch {
    ElMessage.error('停止请求失败，请检查任务状态或管理员权限')
  }
}

async function recoverStale(target: CollectionTargetState): Promise<void> {
  if (!target.active_task) return
  try {
    await ElMessageBox.confirm(
      '仅当心跳超过 3 分钟且来源租约失效时允许恢复。系统会保留任务和检查点，重新派发。',
      '恢复异常任务',
      { type: 'warning' },
    )
    await recoverStaleCollectionTask(target.active_task)
    ElMessage.success('已提交恢复请求，将保留原任务和检查点')
    await loadTargets(true)
  } catch {
    await loadTargets(true)
  }
}

async function submitTestCollection(): Promise<void> {
  if (!createForm.product) {
    ElMessage.warning('请选择手机产品')
    return
  }
  createSubmitting.value = true
  try {
    let targetId = createForm.source_target
    if (!targetId) {
      const source = sources.value.find((item) => item.code === 'HONOR_CLUB')
      if (!source || !createForm.target_url.trim()) {
        ElMessage.warning('没有采集入口，请填写荣耀俱乐部入口 URL')
        return
      }
      const created = await createSourceTarget({
        source: source.id,
        product: createForm.product,
        name: createForm.target_name.trim() || '荣耀俱乐部测试入口',
        target_type: 'COMMUNITY',
        target_url: createForm.target_url.trim(),
        external_id: '',
        is_active: true,
      })
      targetId = created.id
    }
    const task = await createCollectionTask({
      source_target: targetId,
      task_type: 'INCREMENTAL',
      requested_pages: createForm.pages,
    })
    await runCollectionTask(task.id)
    createDialogVisible.value = false
    ElMessage.success(`测试任务 #${task.id} 已启动，最多采集 ${createForm.pages} 页`)
    await loadTargets(true)
    startPolling()
  } catch {
    ElMessage.error('创建失败：请检查采集入口、任务占用或网络配置')
  } finally {
    createSubmitting.value = false
  }
}

function openSchedule(target: CollectionTargetState): void {
  scheduleTarget.value = target
  scheduleForm.enabled = target.schedule_enabled
  scheduleForm.interval_hours = target.schedule_interval_hours ?? 6
  scheduleDialogVisible.value = true
}

async function submitSchedule(): Promise<void> {
  if (!scheduleTarget.value) return
  scheduleSubmitting.value = true
  try {
    await saveCollectionSchedule({
      source_target: scheduleTarget.value.source_target,
      enabled: scheduleForm.enabled,
      interval_hours: scheduleForm.interval_hours,
    })
    scheduleDialogVisible.value = false
    ElMessage.success('定时设置已保存')
    await loadTargets(true)
  } catch {
    error.value = '定时采集保存失败。'
  } finally {
    scheduleSubmitting.value = false
  }
}

async function loadHistory(page = historyPage.value): Promise<void> {
  if (!historyTarget.value) return
  historyLoading.value = true
  try {
    const response = await getCollectionTasks({
      source_target: historyTarget.value.source_target,
      page,
      page_size: 10,
      ordering: '-created_at',
    })
    history.value = response.results
    historyCount.value = response.count
    historyPage.value = page
  } catch {
    error.value = '运行历史加载失败。'
  } finally {
    historyLoading.value = false
  }
}

async function openHistory(target: CollectionTargetState): Promise<void> {
  historyTarget.value = target
  historyVisible.value = true
  historyPage.value = 1
  await loadHistory(1)
}

onMounted(async () => {
  await loadTargets()
  if (hasActiveTarget.value) startPolling()
})
onUnmounted(stopPolling)
</script>

<template>
  <div>
    <div v-if="!embedded" class="page-header">
      <div>
        <h1 class="page-title">采集控制</h1>
        <p class="page-description">可先按指定页数测试采集；全量基线验证通过后才能启用正式增量。</p>
      </div>
      <div>
        <span v-if="refreshedAt" class="refresh-time"
          >最近刷新 {{ refreshedAt }} · 运行中每 5 秒自动更新</span
        ><el-button v-if="auth.canWrite" type="primary" @click="createDialogVisible = true"
          >新建测试采集</el-button
        ><el-button :loading="loading" @click="loadTargets()">刷新</el-button>
      </div>
    </div>

    <el-alert
      v-if="!embedded"
      title="历史任务和反馈会完整保留；全量校验只会刷新、补漏和去重，不会删除已有数据。"
      type="info"
      show-icon
      :closable="false"
      class="notice"
    />
    <el-alert v-if="error" :title="error" type="error" :closable="false" class="notice" />

    <el-card v-if="sharedRows.length" class="notice">
      <template #header>共享采集入口 · 按记录自动识别产品</template>
      <el-alert
        title="测试先检查配置和 DNS；已配置授权时再访问版块首页和一个样本详情首页。不写入反馈、不建立全量基线。"
        type="info"
        :closable="false"
        show-icon
      />
      <div v-for="{ entry, state } in sharedRows" :key="entry.id" class="shared-entry">
        <div class="shared-heading">
          <strong>{{ entry.name }}</strong>
          <el-tag :type="entry.collection_authorized ? 'success' : 'warning'">
            {{ entry.collection_authorized ? '授权已配置' : '授权待确认' }}
          </el-tag>
          <el-tag :type="entry.is_active ? 'success' : 'info'">
            {{ entry.is_active ? '已启用' : '禁用' }}
          </el-tag>
          <el-tag :type="entry.validation_status === 'VALID' ? 'success' : 'info'">
            {{ validationLabels[entry.validation_status] }}
          </el-tag>
        </div>
        <p class="shared-note">
          {{ entry.config_json?.start_date || '不限开始日期' }} 至
          {{ entry.config_json?.end_date || '不限截止日期' }}
          · 采集间隔 {{ entry.config_json?.request_interval_seconds ?? 3 }} 秒
          <span v-if="entry.validated_at"> · 最近测试 {{ formatTime(entry.validated_at) }}</span>
        </p>
        <p v-if="!entry.collection_authorized" class="shared-note">
          可点击测试检查配置和 DNS。未配置授权时不会请求论坛网页。
          取得平台许可后，请由部署管理员配置 HONOR_SHARED_COLLECTION_AUTHORIZED 并重建相关容器。
        </p>
        <el-alert
          v-if="entry.validation_error_message"
          :title="entry.validation_error_message"
          type="warning"
          :closable="false"
        />
        <template v-if="state">
          <p>{{ baselineText(state) }} · {{ currentStatus(state) }}</p>
          <el-alert
            v-if="baselineExceptionCount(state)"
            type="warning"
            :closable="false"
            class="target-error"
          >
            <p>
              全量完成 · {{ state.full_exception_summary?.blocked_count || 0 }} 帖访问受限，
              {{ state.full_exception_summary?.unresolved_count || 0 }} 帖待补采
            </p>
            <div class="thread-detail">
              <a
                v-for="thread in baselineExceptionThreads(state)"
                :key="thread.id"
                :href="thread.url"
                :title="thread.reason"
                target="_blank"
                rel="noopener noreferrer"
                class="exception-link"
                >{{ thread.title || `帖子 ${thread.id}` }}</a
              >
            </div>
            <el-button link type="primary" @click="openHistory(state)">查看完整失败详情</el-button>
          </el-alert>
          <div v-if="state.active_task && activeTask(state)" class="live-progress">
            <strong>{{ collectionPhase(activeTask(state)!) }}</strong>
            <el-progress
              :percentage="activeTask(state)?.progress?.percentage ?? 0"
              :indeterminate="activeTask(state)?.progress?.percentage == null"
              :show-text="activeTask(state)?.progress?.percentage != null"
            />
            <small>总体估算进度 · {{ discoveryProgress(activeTask(state)!) }}</small>
          </div>
          <p v-if="state.active_task">{{ taskProgress(state) }}</p>
          <p v-if="activeTask(state)">
            最近心跳：{{ formatTime(activeTask(state)?.heartbeat_at || null) }}
          </p>
          <el-alert
            v-if="staleTask(state)"
            type="warning"
            :closable="false"
            title="任务心跳超时，系统正在检查是否需要恢复。"
          />
          <el-button
            v-if="staleTask(state) && auth.isAdmin"
            size="small"
            type="warning"
            @click="recoverStale(state)"
          >
            安全恢复
          </el-button>
          <el-alert v-if="state.last_error" type="error" :closable="false" class="target-error">
            <CollectionVerificationError :message="state.last_error" />
            <el-button
              v-if="canFinalizeTarget(state)"
              type="warning"
              size="small"
              :loading="finalizingTaskId === state.last_full_task"
              :disabled="finalizingTaskId !== null"
              @click="finalizeExceptions(state)"
            >
              跳过异常帖子并完成
            </el-button>
          </el-alert>
          <p v-if="activeTask(state)?.waiting_reason">{{ activeTask(state)?.waiting_reason }}</p>
        </template>
        <p v-if="state?.active_task" class="shared-note">当前入口有任务，请在任务结束后测试。</p>
        <div v-if="auth.isAdmin" class="shared-actions">
          <el-button
            :disabled="Boolean(state?.active_task) || sharedBusy !== null"
            @click="openSharedEdit(entry)"
          >
            编辑配置
          </el-button>
          <el-button
            :disabled="
              (!entry.is_active && !entry.collection_authorized) ||
              Boolean(state?.active_task) ||
              sharedBusy !== null
            "
            @click="toggleSharedEntry(entry)"
          >
            {{ entry.is_active ? '禁用' : '启用' }}
          </el-button>
          <el-button
            :loading="sharedBusy === entry.id"
            :disabled="Boolean(state?.active_task) || sharedBusy !== null"
            @click="testSharedEntry(entry)"
          >
            测试连接 / 验证
          </el-button>
          <template v-if="state">
            <el-button
              type="primary"
              :disabled="
                !entry.collection_authorized ||
                entry.validation_status !== 'VALID' ||
                Boolean(state.active_task) ||
                sharedBusy !== null
              "
              @click="startSharedEntry(state, 'smart')"
            >
              智能采集
            </el-button>
            <el-button
              :disabled="
                !entry.collection_authorized ||
                entry.validation_status !== 'VALID' ||
                Boolean(state.active_task) ||
                sharedBusy !== null
              "
              @click="startSharedEntry(state, 'full')"
            >
              全量
            </el-button>
            <el-button
              :disabled="
                !entry.collection_authorized ||
                entry.validation_status !== 'VALID' ||
                !state.full_verified ||
                Boolean(state.active_task) ||
                sharedBusy !== null
              "
              @click="startSharedEntry(state, 'incremental')"
            >
              增量
            </el-button>
            <el-button
              :disabled="!entry.collection_authorized || !state.full_verified"
              @click="openSchedule(state)"
            >
              定时设置
            </el-button>
            <el-button
              v-if="
                state.active_task && ['PENDING', 'RUNNING'].includes(state.active_task_status || '')
              "
              @click="controlTask(state.active_task, 'pause')"
            >
              暂停
            </el-button>
            <el-button
              v-if="
                state.active_task &&
                state.active_task_status === 'PAUSED' &&
                !activeTask(state)?.waiting_reason?.startsWith('等待 Worker')
              "
              @click="controlTask(state.active_task, 'resume')"
            >
              继续
            </el-button>
            <el-button v-if="state.active_task" @click="stopActive(state)">停止</el-button>
            <el-button @click="openHistory(state)">任务历史</el-button>
          </template>
        </div>
      </div>
    </el-card>
    <el-dialog v-model="sharedEditVisible" title="共享采集入口配置" width="min(540px, 94vw)">
      <el-form label-width="100px">
        <el-form-item label="开始日期">
          <el-date-picker v-model="sharedForm.start" type="date" value-format="YYYY-MM-DD" />
        </el-form-item>
        <el-form-item label="截止日期">
          <el-date-picker v-model="sharedForm.end" type="date" value-format="YYYY-MM-DD" />
        </el-form-item>
        <el-form-item label="列表排序">
          <el-select v-model="sharedForm.sort">
            <el-option label="最新发帖" value="dateline" />
            <el-option label="最新回复" value="lastpost" />
          </el-select>
        </el-form-item>
        <el-form-item label="采集间隔">
          <el-input-number
            v-model="sharedForm.interval"
            :min="3"
            :max="60"
            :step="1"
            :precision="0"
          />
          <span style="margin-left: 8px">秒</span>
          <div class="shared-note">
            相邻网页请求的最小间隔，默认 3 秒；运行中修改在下一分块生效。
          </div>
        </el-form-item>
        <el-form-item label="优先分类 ID">
          <el-input v-model="sharedForm.priorities" placeholder="可选，多个数字 ID 用逗号分隔" />
        </el-form-item>
        <el-alert
          title="日期留空表示不限制对应边界；全量任务可能耗时较长。"
          type="warning"
          :closable="false"
        />
      </el-form>
      <template #footer>
        <el-button @click="sharedEditVisible = false">取消</el-button>
        <el-button type="primary" :loading="sharedBusy !== null" @click="saveSharedEdit">
          保存
        </el-button>
      </template>
    </el-dialog>
    <el-dialog v-model="testVisible" title="共享入口连接测试结果" width="min(580px, 94vw)">
      <template v-if="testResult">
        <el-alert
          :type="testResult.valid ? 'success' : 'error'"
          :title="testResult.detail"
          :closable="false"
        />
        <el-descriptions :column="1" border>
          <el-descriptions-item label="结果代码">{{
            testResult.code || 'PASS'
          }}</el-descriptions-item>
          <el-descriptions-item label="检测阶段">{{
            testResult.report.stage || '—'
          }}</el-descriptions-item>
          <el-descriptions-item label="DNS">{{ testDnsStatus }}</el-descriptions-item>
          <el-descriptions-item v-if="testResult.report.http_checked === false" label="网页访问">
            未执行：采集授权尚未配置
          </el-descriptions-item>
          <el-descriptions-item label="列表分页估计">{{
            testResult.report.advertised_pages ?? '未知'
          }}</el-descriptions-item>
          <el-descriptions-item label="列表 HTTP / 耗时">
            {{ testResult.report.http_status ?? '—' }} /
            {{ testResult.report.elapsed_ms ?? '—' }} ms
          </el-descriptions-item>
          <el-descriptions-item label="解析帖子数量">{{
            testResult.report.parsed_thread_count ?? '—'
          }}</el-descriptions-item>
          <el-descriptions-item label="样本帖子 ID">{{
            testResult.report.sample_thread_id ?? '—'
          }}</el-descriptions-item>
          <el-descriptions-item label="详情 HTTP / 耗时">
            {{ testResult.report.detail_http_status ?? '—' }} /
            {{ testResult.report.detail_elapsed_ms ?? '—' }} ms
          </el-descriptions-item>
          <el-descriptions-item label="样本首页回复">{{
            testResult.report.sample_reply_count ?? '—'
          }}</el-descriptions-item>
        </el-descriptions>
        <p v-if="testResult.code === 'AUTHORIZATION_REQUIRED'">
          当前仅完成配置与 DNS 检查，尚不能判断论坛是否限制 HTTP 请求。
          取得平台许可并配置授权后，可再次点击测试。
        </p>
        <p>测试遇到限制将立即停止；不会自动重试，也不会写入反馈或启动正式任务。</p>
      </template>
    </el-dialog>

    <div v-loading="loading" class="target-grid">
      <el-card
        v-for="target in productTargets"
        :key="target.product_id"
        class="target-card"
        shadow="hover"
      >
        <div
          class="card-heading"
          role="button"
          tabindex="0"
          @click="toggleExpanded(target)"
          @keydown.enter.prevent="toggleExpanded(target)"
          @keydown.space.prevent="toggleExpanded(target)"
        >
          <div>
            <h2>{{ target.product_name }}</h2>
            <p>{{ target.source_name }} · {{ target.target_name }}</p>
          </div>
          <el-tag
            :type="
              target.active_task ? 'primary' : target.status === 'DEGRADED' ? 'danger' : 'info'
            "
          >
            {{ currentStatus(target) }}
          </el-tag>
        </div>

        <template v-if="isExpanded(target)">
          <div v-if="target.active_task" class="live-progress">
            <strong>实时采集状态</strong>
            <p v-if="activeTask(target)">
              <strong>{{ collectionPhase(activeTask(target)!) }}</strong> ·
              {{ discoveryProgress(activeTask(target)!) }}
            </p>
            <el-progress
              v-if="activeTask(target)"
              :percentage="activeTask(target)?.progress?.percentage ?? 0"
              :indeterminate="activeTask(target)?.progress?.percentage == null"
              :show-text="activeTask(target)?.progress?.percentage != null"
            />
            <small v-if="activeTask(target)">总体估算进度</small>
            <p>{{ taskProgress(target) }}</p>
            <p v-if="activeTask(target)?.waiting_reason">
              {{ activeTask(target)?.waiting_reason }}
            </p>
            <el-button
              v-if="
                auth.canWrite &&
                activeTask(target)?.task_type === 'FULL' &&
                ['PENDING', 'RUNNING'].includes(activeTask(target)?.status || '')
              "
              size="small"
              @click="controlTask(target.active_task!, 'pause')"
              >暂停</el-button
            >
            <el-button
              v-if="
                auth.canWrite &&
                activeTask(target)?.status === 'PAUSED' &&
                !activeTask(target)?.waiting_reason?.startsWith('等待 Worker')
              "
              size="small"
              @click="controlTask(target.active_task!, 'resume')"
              >继续</el-button
            >
            <p>
              状态：{{ activeTask(target)?.status || target.active_task_status }} · 最近心跳：{{
                formatTime(activeTask(target)?.heartbeat_at || null)
              }}
            </p>
            <el-alert
              v-if="staleTask(target)"
              type="warning"
              :closable="false"
              title="任务心跳超过 3 分钟。系统将检查执行租约并尝试自动恢复，请勿重复创建任务。"
            /><el-button size="small" @click="openHistory(target)">查看任务详情</el-button
            ><el-button
              v-if="
                auth.canWrite &&
                ['PENDING', 'RUNNING', 'PAUSED'].includes(
                  activeTask(target)?.status || target.active_task_status || '',
                )
              "
              size="small"
              type="danger"
              plain
              @click="stopActive(target)"
              >停止采集</el-button
            ><el-button
              v-if="staleTask(target) && auth.canWrite"
              size="small"
              type="warning"
              @click="recoverStale(target)"
              >安全恢复</el-button
            >
          </div>
          <div class="state-block" :class="{ verified: target.full_verified }">
            <span class="state-label">数据基线</span>
            <strong>{{ baselineText(target) }}</strong>
            <small v-if="target.full_verified_at"
              >验证于 {{ formatTime(target.full_verified_at) }}</small
            >
          </div>

          <el-alert
            v-if="baselineExceptionCount(target)"
            type="warning"
            :closable="false"
            class="target-error"
          >
            <p>
              全量完成 · {{ target.full_exception_summary?.blocked_count || 0 }} 帖访问受限，
              {{ target.full_exception_summary?.unresolved_count || 0 }} 帖待补采
            </p>
            <div class="thread-detail">
              <a
                v-for="thread in baselineExceptionThreads(target)"
                :key="thread.id"
                :href="thread.url"
                :title="thread.reason"
                target="_blank"
                rel="noopener noreferrer"
                class="exception-link"
                >{{ thread.title || `帖子 ${thread.id}` }}</a
              >
            </div>
            <el-button link type="primary" @click="openHistory(target)">查看完整失败详情</el-button>
          </el-alert>

          <div class="facts">
            <div>
              <span>自动增量</span>
              <strong v-if="target.schedule_enabled"
                >每 {{ target.schedule_interval_hours }} 小时</strong
              >
              <strong v-else>未启用</strong>
            </div>
            <div>
              <span>最近成功</span>
              <strong>{{ formatTime(target.last_success_at) }}</strong>
            </div>
            <div>
              <span>最近验证帖子</span>
              <strong>{{ target.last_verified_thread_count || '—' }}</strong>
            </div>
          </div>

          <el-alert v-if="target.last_error" type="error" :closable="false" class="target-error">
            <CollectionVerificationError :message="target.last_error" />
            <el-button
              v-if="canFinalizeTarget(target)"
              type="warning"
              size="small"
              :loading="finalizingTaskId === target.last_full_task"
              :disabled="finalizingTaskId !== null"
              @click="finalizeExceptions(target)"
            >
              跳过异常帖子并完成
            </el-button>
          </el-alert>

          <div class="card-actions">
            <el-radio-group
              v-model="modeByProduct[target.product_id]"
              :disabled="productBusy(target)"
            >
              <el-radio-button value="FULL">全量</el-radio-button>
              <el-radio-button value="INCREMENTAL">增量</el-radio-button>
              <el-radio-button value="PAGES">测试采集（指定页数）</el-radio-button>
            </el-radio-group>
            <el-input-number
              v-if="(modeByProduct[target.product_id] || 'PAGES') === 'PAGES'"
              v-model="pagesByProduct[target.product_id]"
              :min="1"
              :max="10"
              :disabled="productBusy(target)"
            />
            <el-button
              type="primary"
              :disabled="!auth.canWrite || productBusy(target)"
              :loading="startingIds.has(target.id)"
              @click="startProductCollection(target)"
              >开始采集</el-button
            >
            <el-button :disabled="!auth.canWrite" @click="openSchedule(target)">定时设置</el-button>
            <el-button @click="openHistory(target)">运行历史</el-button>
          </div>
        </template>
      </el-card>
      <el-empty v-if="!loading && !targets.length" description="暂无可用采集入口" />
    </div>

    <el-dialog v-model="createDialogVisible" title="新建测试采集任务" width="min(520px, 94vw)">
      <el-form label-position="top">
        <el-form-item label="手机产品"
          ><el-select
            v-model="createForm.product"
            filterable
            placeholder="选择产品"
            style="width: 100%"
            @change="createForm.source_target = undefined"
            ><el-option
              v-for="product in products"
              :key="product.id"
              :label="product.name"
              :value="product.id" /></el-select
        ></el-form-item>
        <el-form-item label="已有采集入口"
          ><el-select
            v-model="createForm.source_target"
            clearable
            placeholder="没有入口时可在下方新建"
            style="width: 100%"
            ><el-option
              v-for="entry in availableEntries"
              :key="entry.id"
              :label="entry.label"
              :value="entry.id" /></el-select
        ></el-form-item>
        <template v-if="!createForm.source_target">
          <el-form-item label="荣耀俱乐部入口 URL"
            ><el-input
              v-model="createForm.target_url"
              placeholder="https://club.honor.com/cn/threadtopic-..."
          /></el-form-item>
          <el-form-item label="入口名称"
            ><el-input v-model="createForm.target_name" placeholder="荣耀俱乐部测试入口"
          /></el-form-item>
        </template>
        <el-form-item label="最多采集页数"
          ><el-input-number v-model="createForm.pages" :min="1" :max="10"
        /></el-form-item>
        <el-alert
          type="info"
          :closable="false"
          title="测试采集无需全量基线；只保存本次采集结果，不标记全量完成。新入口需符合来源 URL 校验规则。"
        />
      </el-form>
      <template #footer
        ><el-button @click="createDialogVisible = false">取消</el-button
        ><el-button type="primary" :loading="createSubmitting" @click="submitTestCollection"
          >创建并启动</el-button
        ></template
      >
    </el-dialog>

    <el-dialog v-model="scheduleDialogVisible" title="定时增量设置" width="min(460px, 92vw)">
      <el-form label-position="top">
        <el-form-item label="采集入口">
          <strong>{{ scheduleTarget?.product_name }} / {{ scheduleTarget?.target_name }}</strong>
        </el-form-item>
        <el-form-item label="启用自动增量">
          <el-switch v-model="scheduleForm.enabled" />
        </el-form-item>
        <el-form-item label="执行频率">
          <el-input-number v-model="scheduleForm.interval_hours" :min="1" :max="168" />
          <span class="schedule-unit">小时</span>
        </el-form-item>
        <el-alert
          title="全量基线未验证时会记录跳过，不会创建或堆积增量任务；验证通过后按此频率运行。"
          type="info"
          :closable="false"
        />
      </el-form>
      <template #footer>
        <el-button @click="scheduleDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="scheduleSubmitting" @click="submitSchedule"
          >保存</el-button
        >
      </template>
    </el-dialog>

    <el-drawer v-model="historyVisible" size="min(900px, 96vw)" title="运行历史">
      <p v-if="historyTarget" class="history-subtitle">
        {{ historyTarget.product_name }} · {{ historyTarget.source_name }} ·
        {{ historyTarget.target_name }}
      </p>
      <el-table v-loading="historyLoading" :data="history" empty-text="暂无历史任务">
        <el-table-column prop="id" label="任务" width="75" />
        <el-table-column label="触发" width="80">
          <template #default="{ row }: { row: CollectionTask }">{{
            triggerLabels[row.trigger_type]
          }}</template>
        </el-table-column>
        <el-table-column prop="task_type" label="类型" width="110" />
        <el-table-column label="状态" width="140">
          <template #default="{ row }: { row: CollectionTask }">
            <el-tag :type="hasFullExceptions(row) ? 'warning' : statusType[row.status]">
              {{ hasFullExceptions(row) ? '完成（有例外）' : row.status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="开始" min-width="135">
          <template #default="{ row }: { row: CollectionTask }">{{
            formatTime(row.started_at)
          }}</template>
        </el-table-column>
        <el-table-column label="新增 / 重复 / 失败" min-width="150">
          <template #default="{ row }: { row: CollectionTask }">
            {{ row.new_records }} / {{ row.duplicate_records }} / {{ row.failure_count }}
          </template>
        </el-table-column>
        <el-table-column label="完整性" width="100">
          <template #default="{ row }: { row: CollectionTask }">
            {{
              row.task_type === 'FULL'
                ? hasFullExceptions(row)
                  ? '有例外'
                  : row.completion_verified
                    ? '通过'
                    : '未通过'
                : '—'
            }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }: { row: CollectionTask }">
            <el-button link type="primary" @click="selectedTask = row">详情</el-button>
            <el-button v-if="canResumeHistory(row)" link type="primary" @click="resumeHistory(row)"
              >继续采集</el-button
            >
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        v-if="historyCount > 10"
        class="history-pagination"
        layout="prev, pager, next, total"
        :current-page="historyPage"
        :page-size="10"
        :total="historyCount"
        @current-change="loadHistory"
      />
    </el-drawer>

    <el-dialog
      :model-value="Boolean(selectedTask)"
      title="任务详情"
      width="min(700px, 94vw)"
      @close="selectedTask = null"
    >
      <el-descriptions v-if="selectedTask" :column="1" border>
        <el-descriptions-item
          v-if="auth.canWrite && selectedTask.verification_report?.discovered_threads"
          label="历史补采"
        >
          <el-button @click="backfill = !backfill">配置历史补采</el-button>
          <div v-if="backfill">
            <el-select v-model="backfillScope" aria-label="补采范围">
              <el-option value="failed" label="失败详情" />
              <el-option value="discrepancy" label="回复数量差异" />
              <el-option value="selected" label="指定帖子" />
            </el-select>
            <el-input v-model="backfillIds" placeholder="可按帖子 ID 缩小范围" />
            <el-button type="primary" @click="submitBackfill">提交补采（需要授权）</el-button>
          </div>
        </el-descriptions-item>
        <el-descriptions-item label="任务">#{{ selectedTask.id }}</el-descriptions-item>
        <el-descriptions-item label="触发 / 类型 / 状态">
          {{ triggerLabels[selectedTask.trigger_type] }} / {{ selectedTask.task_type }} /
          {{ hasFullExceptions(selectedTask) ? '完成（有例外）' : selectedTask.status }}
        </el-descriptions-item>
        <el-descriptions-item label="执行阶段">{{
          collectionPhase(selectedTask)
        }}</el-descriptions-item>
        <el-descriptions-item label="总体估算进度">
          <el-progress
            :percentage="selectedTask.progress?.percentage ?? 0"
            :show-text="selectedTask.progress?.percentage != null"
          />
          <span v-if="selectedTask.progress?.percentage == null">总量尚未确定</span>
        </el-descriptions-item>
        <el-descriptions-item label="发现进度">{{
          discoveryProgress(selectedTask)
        }}</el-descriptions-item>
        <el-descriptions-item label="统计">
          新增 {{ selectedTask.new_records }}，重复 {{ selectedTask.duplicate_records }}，失败
          {{ selectedTask.failure_count }}
        </el-descriptions-item>
        <el-descriptions-item label="失败帖子及原因">
          <template v-if="selectedFailedThreads.length">
            <div v-for="thread in selectedFailedThreads" :key="thread.id" class="thread-detail">
              <a :href="thread.url" target="_blank" rel="noopener noreferrer">
                {{ thread.title || `帖子 ${thread.id}` }}
              </a>
              <span v-if="thread.title">（{{ thread.id }}）</span>
              <span v-if="thread.attempts != null"> · 已尝试 {{ thread.attempts }} 次</span>
              <span v-if="thread.nextReplyPage != null">
                · 待采回复页 {{ thread.nextReplyPage }}</span
              >
              <div>{{ thread.reason || '原因未记录' }}</div>
            </div>
          </template>
          <span v-else>无未解决的帖子级失败；请查看下方任务错误及完整性报告。</span>
        </el-descriptions-item>
        <el-descriptions-item label="访问受限跳过（不计为采集失败）">
          <div v-if="selectedTask.progress?.blocked_threads">
            共 {{ selectedTask.progress.blocked_threads }} 帖；可访问帖子继续采集。
          </div>
          <template
            v-if="
              Array.isArray(selectedTask.verification_report?.access_blocked_thread_details) &&
              selectedTask.verification_report.access_blocked_thread_details.length
            "
          >
            <div
              v-for="thread in selectedTask.verification_report.access_blocked_thread_details"
              :key="String(thread.thread_id)"
            >
              <a :href="String(thread.thread_url)" target="_blank" rel="noopener noreferrer"
                >帖子 {{ thread.thread_id }}</a
              >
              · 已尝试 {{ thread.attempts }} 次 · {{ thread.last_error || '访问受限' }}
            </div>
          </template>
          <span v-else-if="selectedTask.progress?.blocked_threads"
            >详情将在本次采集结束后汇总。</span
          >
          <span v-else>无</span>
        </el-descriptions-item>
        <el-descriptions-item label="完整性报告">
          <pre>{{ formatReport(selectedTask.verification_report) }}</pre>
        </el-descriptions-item>
        <el-descriptions-item label="采集断点">
          <pre>{{ formatReport(selectedTask.last_checkpoint) }}</pre>
        </el-descriptions-item>
        <el-descriptions-item label="错误">
          <CollectionVerificationError
            :message="selectedTask.error_message"
            :report="selectedTask.verification_report"
          />
        </el-descriptions-item>
      </el-descriptions>
    </el-dialog>
  </div>
</template>

<style scoped>
.shared-entry {
  padding: 14px 0;
  border-bottom: 1px solid var(--el-border-color);
}
.shared-heading,
.shared-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.shared-actions :deep(.el-button) {
  margin: 0;
}
.shared-note {
  color: var(--el-text-color-secondary);
}

.exception-link {
  display: inline-block;
  margin-right: 12px;
  color: var(--el-color-primary);
  text-decoration: underline;
}
.thread-detail {
  padding: 6px 0;
  overflow-wrap: anywhere;
}
.live-progress {
  margin-top: 16px;
  padding: 14px;
  border: 1px solid var(--el-border-color);
  border-radius: 10px;
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}
.live-progress p {
  margin: 8px 0;
  overflow-wrap: anywhere;
}
.refresh-time {
  margin-right: 12px;
  color: var(--el-text-color-regular);
  font-size: 12px;
}
.notice {
  margin-bottom: 16px;
}
.target-grid {
  display: grid;
  gap: 16px;
  min-height: 120px;
}
.target-card {
  border-radius: 14px;
}
.card-heading {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
}
.card-heading h2 {
  margin: 0 0 5px;
  font-size: 20px;
  color: var(--el-text-color-primary);
}
.card-heading p,
.history-subtitle {
  margin: 0;
  color: var(--el-text-color-regular);
}
.state-block {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 9px;
  margin: 18px 0;
  padding: 14px 16px;
  border-radius: 10px;
  border: 1px solid var(--el-color-warning-light-5);
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}
.state-block.verified {
  border-color: var(--el-color-success-light-5);
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}
.state-block small {
  color: var(--el-text-color-regular);
}
.state-label {
  color: var(--el-text-color-regular);
  margin-right: 4px;
}
.facts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
.facts div {
  padding: 12px 14px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
}
.facts span {
  display: block;
  margin-bottom: 7px;
  color: var(--el-text-color-regular);
  font-size: 13px;
}
.facts strong {
  color: var(--el-text-color-primary);
}
.target-error {
  margin-top: 14px;
}
.card-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 18px;
}
.card-actions .el-button {
  margin-left: 0;
}
.schedule-unit {
  margin-left: 8px;
}
.history-subtitle {
  margin-bottom: 16px;
}
.history-pagination {
  justify-content: flex-end;
  margin-top: 18px;
}
pre {
  margin: 0;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
  max-height: 320px;
  overflow: auto;
}
@media (max-width: 720px) {
  .facts {
    grid-template-columns: 1fr;
  }
  .card-heading {
    align-items: center;
  }
  .card-actions .el-button {
    flex: 1 1 calc(50% - 8px);
  }
}
</style>
