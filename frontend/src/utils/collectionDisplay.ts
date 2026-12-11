import type { CollectionStatus, CollectionTask } from '@/types/api'

export const collectionStatusLabels: Record<CollectionStatus, string> = {
  PENDING: '等待中',
  RUNNING: '采集中',
  PAUSED: '已暂停',
  SUCCESS: '成功',
  FAILED: '失败',
  CANCELLED: '已取消',
  STOPPING: '正在停止',
}

export const collectionTypeLabels: Record<CollectionTask['task_type'], string> = {
  FULL: '全量采集',
  INCREMENTAL: '增量采集',
}

const labels: Record<string, string> = {
  phase: '执行阶段',
  page: '页码',
  page_size: '每页数量',
  page_kind: '页面类型',
  next_topic_page: '下一列表页',
  expected_topic_pages: '预计列表总页数',
  scanned_topic_pages: '已扫描列表页数',
  topic_page: '列表页码',
  topic_page_count_reliable: '列表总页数可信',
  current_thread_id: '当前帖子编号',
  last_thread_id: '最近处理帖子编号',
  thread_id: '帖子编号',
  thread_url: '帖子链接',
  thread_index: '帖子处理位置',
  next_reply_page: '下一回复页',
  expected_reply_pages: '预计回复总页数',
  reply_pages_scanned: '已扫描回复页数',
  source_reported_reply_count: '来源显示回复数',
  collected_reply_count: '已采集回复数',
  reply_count: '回复数量',
  reply_count_snapshot: '历史回复数量快照',
  reply_count_discrepancies: '回复数有差异的帖子数',
  discovered_threads: '已发现帖子数',
  product_matched_threads: '匹配产品的帖子数',
  product_skipped_threads: '产品不匹配跳过数',
  access_blocked_skipped_threads: '访问受限跳过数',
  access_blocked_thread_details: '访问受限帖子明细',
  accessible_scope_verified: '可访问范围验证通过',
  thread_details_success: '详情采集成功数',
  thread_details_failed: '详情采集失败数',
  retry_count: '重试次数',
  unresolved_thread_ids: '未解决帖子编号',
  unresolved_thread_details: '未解决帖子明细',
  unresolved_pages: '未解决页面',
  completion_verified: '完整性验证通过',
  verification_warnings: '完整性提示',
  completed: '处理已结束',
  historical_backfill: '历史补采',
  attempts: '尝试次数',
  last_error: '最近错误',
  skip_reason: '跳过原因',
  cursor: '继续位置',
  next_cursor: '下一继续位置',
  last_comment_id: '最近评论编号',
  sort_mode: '排序方式',
  new_threads: '新增帖子数',
  known_threads: '已知帖子数',
  new_records: '新增记录数',
  duplicate_records: '重复记录数',
  success_count: '成功数',
  skipped_count: '跳过数',
  failure_count: '失败数',
  stopped_at_known_boundary: '已到历史数据边界',
  fast_skipped_threads: '快速跳过帖子数',
  thread_errors: '帖子错误明细',
  max_pages: '最大页数',
  max_topic_pages: '最大列表页数',
  max_threads: '最大帖子数',
  is_last_page: '已到末页',
  topic_id: '话题编号',
  forum_id: '版块编号',
  product_id: '产品编号',
  listing_data: '列表记录',
  status: '状态',
  error_message: '错误信息',
}

const values: Record<string, Record<string, string>> = {
  phase: {
    discovery: '扫描帖子列表',
    collection: '采集帖子和回复',
    retry: '重试失败帖子',
    verification: '校验采集完整性',
    completed: '处理已结束',
  },
  page_kind: { topic: '话题列表', forum: '版块列表', thread: '帖子详情', comments: '评论' },
  skip_reason: {
    UNCHANGED_REPLY_COUNT: '回复数量未变化',
    PRODUCT_NOT_MATCHED: '产品不匹配',
  },
  sort_mode: { CURRENT_PAGE_DEFAULT: '页面默认排序', dateline: '最新发帖', lastpost: '最新回复' },
  status: collectionStatusLabels,
}

function displayValue(key: string, value: unknown): unknown {
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'string') return values[key]?.[value] ?? value
  if (Array.isArray(value)) return value.map((item) => displayValue(key, item))
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([name, item]) => [labels[name] ?? name, displayValue(name, item)]),
    )
  }
  return value
}

export function collectionReportText(report: Record<string, unknown>): string {
  return JSON.stringify(displayValue('', report), null, 2)
}

export function checkpointProgress(checkpoint: Record<string, unknown>): string {
  const priority =
    checkpoint.phase === 'discovery'
      ? ['next_topic_page', 'scanned_topic_pages', 'expected_topic_pages']
      : ['current_thread_id', 'next_reply_page', 'topic_page', 'thread_index', 'last_thread_id']
  const keys = [...new Set([...priority, ...Object.keys(checkpoint)])]
  return keys
    .filter((key) => {
      const value = checkpoint[key]
      return (
        labels[key] &&
        /page|thread|cursor/i.test(key) &&
        (typeof value === 'number' || (typeof value === 'string' && value !== ''))
      )
    })
    .slice(0, 3)
    .map((key) => `${labels[key]}：${displayValue(key, checkpoint[key])}`)
    .join(' · ')
}
