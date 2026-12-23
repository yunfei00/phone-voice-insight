import { setActivePinia } from 'pinia'
import ElementPlus from 'element-plus'
import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getAssistantConversations,
  getPagePreference,
  getSources,
  streamAssistantChat,
  testSharedSourceTarget,
} from '@/api'
import App from '@/App.vue'
import router from '@/router'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'
import type { AssistantConversation, SourceTarget } from '@/types/api'

vi.mock('@/api', () => ({
  getHealth: vi.fn().mockResolvedValue({
    status: 'ok',
    service: 'phone-voice-insight-backend',
    database: 'ok',
    redis: 'ok',
  }),
  getProducts: vi.fn().mockResolvedValue({ count: 1, results: [] }),
  getSources: vi.fn().mockResolvedValue({ count: 2, results: [] }),
  getDashboardOverview: vi.fn().mockResolvedValue({
    raw_feedback: 0,
    valid_feedback: 0,
    ai_analyzed: 0,
    explicit_issue_feedback: 0,
    watch_issue_count: 0,
    latest_data_at: null,
    published_time_fallback_count: 0,
    disclaimer: '',
    watchlist: [],
  }),
  getDashboardTrends: vi.fn().mockResolvedValue([]),
  getDashboardCategories: vi.fn().mockResolvedValue([]),
  getDashboardProducts: vi.fn().mockResolvedValue([]),
  getReviews: vi.fn().mockResolvedValue({ count: 0, results: [] }),
  getReviewFacets: vi.fn().mockResolvedValue({ variants: [], regions: [], ratings: [] }),
  getReviewMetadataCompleteness: vi.fn().mockResolvedValue({
    summary: {
      total: 100,
      published_at_count: 98,
      published_at_rate: 0.98,
      ip_location_count: 75,
      ip_location_rate: 0.75,
      profile_region_count: 0,
      profile_region_rate: 0,
    },
    by_product: [],
    by_record_type: [],
    failure_reasons: {
      published_at: { source_time_missing: 2 },
      ip_location: { source_ip_location_missing: 25 },
      profile_region: { profile_region_not_publicly_labeled: 100 },
    },
  }),
  getThreadTrees: vi.fn().mockResolvedValue({
    count: 0,
    next: null,
    previous: null,
    total_threads: 0,
    matched_reply_count: 0,
    results: [],
  }),
  getCollectionTasks: vi.fn().mockResolvedValue({ count: 0, results: [] }),
  getCollectionTargets: vi.fn().mockResolvedValue({ count: 0, results: [] }),
  testSharedSourceTarget: vi.fn(),
  getAssistantConversations: vi.fn().mockResolvedValue([]),
  getAssistantMessages: vi.fn().mockResolvedValue([]),
  getPagePreference: vi.fn().mockResolvedValue({}),
  savePagePreference: vi.fn().mockResolvedValue(undefined),
  streamAssistantChat: vi.fn().mockResolvedValue(undefined),
  getAnalysisSummary: vi.fn().mockResolvedValue({
    eligible_corpus: 98,
    analyzed_reviews: 20,
    success: 18,
    failed: 2,
    pending: 0,
    average_confidence: 0.9,
    schema_failures: 0,
    evidence_failures: 0,
    evaluated: 0,
    evaluation_accuracy: {
      aspect: null,
      sentiment: null,
      issue: null,
      scenario: null,
      evidence: null,
      context: null,
    },
  }),
  getAIConfiguration: vi.fn().mockResolvedValue({
    provider: 'openai_compatible',
    model: 'deepseek-chat',
    prompt_version: 'review_analysis_v3',
    configured: true,
    concurrency: 2,
  }),
  getAnalysisBatches: vi.fn().mockResolvedValue([]),
  getAnalysisResults: vi.fn().mockResolvedValue({ count: 0, results: [] }),
  getSamplePreview: vi.fn().mockResolvedValue({
    sample_version: 'phase5-poc-v2',
    count: 20,
    ai_status: 'NOT_RUN',
    items: [],
  }),
  getDataQualitySummary: vi.fn().mockResolvedValue({
    total: 0,
    eligible: 0,
    excluded: 0,
    eligibility_rate: 0,
    categories: {
      official: 0,
      low_information: 0,
      promotional: 0,
      noise: 0,
      duplicate: 0,
      product_not_matched: 0,
      empty: 0,
    },
    exclusion_reasons: {},
  }),
  getCurrentUser: vi.fn(),
  login: vi.fn(),
  logout: vi.fn(),
  changePassword: vi.fn(),
}))

const expectedNavigationLabels = [
  '手机用户声音',
  '通信智能看板',
  'AI智能助手',
  '产品对比中心',
  '用户问题洞察',
  'AI洞察报告',
]
async function mountApp(
  path = '/dashboard',
  role: 'ADMIN' | 'ANALYST' | 'VIEWER' = 'VIEWER',
  enabled = true,
) {
  const container = document.createElement('div')
  document.body.appendChild(container)
  const app = createApp(App)
  app.use(pinia)
  app.use(router)
  app.use(ElementPlus)
  const auth = useAuthStore(pinia)
  auth.token = 'test-token'
  auth.user = {
    id: 1,
    username: 'test-user',
    email: '',
    first_name: '',
    last_name: '',
    role,
    can_use_assistant: enabled,
    is_active: true,
    last_login: null,
    date_joined: '2026-01-01T00:00:00Z',
  }
  auth.initialized = true
  await router.push(path)
  await router.isReady()
  app.mount(container)
  await new Promise((resolve) => setTimeout(resolve, 0))
  await nextTick()
  return { app, container }
}

describe('App', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    window.localStorage.clear()
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1440 })
    setActivePinia(pinia)
  })

  it('桌面默认展开且只显示一组菜单', async () => {
    const { app, container } = await mountApp()

    expect(container.textContent).toContain('Phone Voice Insight')
    expect(container.textContent).toContain('手机用户声音')
    expect(container.textContent).toContain('数据状态正常')
    const navigationLabels = Array.from(container.querySelectorAll('.nav-menu .el-menu-item')).map(
      (item) => item.textContent?.trim(),
    )
    expect(navigationLabels).toEqual(expectedNavigationLabels)
    expect(new Set(navigationLabels).size).toBe(expectedNavigationLabels.length)
    expect(container.querySelector('.el-menu--collapse')).toBeNull()
    expect(container.querySelector('.brand-copy')).not.toBeNull()

    app.unmount()
  })

  it('AI智能助手按服务端权限控制菜单和直接访问', async () => {
    const allowed = await mountApp('/ai-assistant', 'VIEWER')
    expect(router.currentRoute.value.path).toBe('/ai-assistant')
    expect(allowed.container.textContent).not.toContain('评测中心')
    allowed.app.unmount()
    const viewer = await mountApp('/ai-assistant', 'VIEWER', false)
    await nextTick()
    expect(router.currentRoute.value.path).toBe('/dashboard')
    expect(viewer.container.textContent).not.toContain('AI智能助手')
    viewer.app.unmount()

    const analyst = await mountApp('/dashboard', 'ANALYST')
    expect(analyst.container.textContent).toContain('AI智能助手')
    analyst.app.unmount()

    const admin = await mountApp('/dashboard', 'ADMIN')
    expect(admin.container.textContent).toContain('AI智能助手')
    admin.app.unmount()
  })

  it('折叠后启用 ElMenu collapse、只保留图标并持久化', async () => {
    const { app, container } = await mountApp()

    const collapseButton = container.querySelector<HTMLButtonElement>('.collapse-button')
    expect(collapseButton?.getAttribute('aria-label')).toBe('收起菜单')
    collapseButton?.click()
    await nextTick()
    await new Promise((resolve) => setTimeout(resolve, 350))

    expect(container.querySelector('.sidebar')?.classList.contains('collapsed')).toBe(true)
    expect(container.querySelector('.nav-menu')?.classList.contains('el-menu--collapse')).toBe(true)
    expect(container.querySelector('.brand-copy')).toBeNull()
    expect(container.querySelectorAll('.nav-menu .el-menu-item')).toHaveLength(
      expectedNavigationLabels.length,
    )
    expect(container.querySelectorAll('.nav-menu .el-menu-item .el-icon')).toHaveLength(
      expectedNavigationLabels.length,
    )
    expect(collapseButton?.getAttribute('aria-label')).toBe('展开菜单')
    expect(collapseButton?.textContent?.trim()).toBe('')
    expect(window.localStorage.getItem('pvi.sidebar.collapsed')).toBe('true')

    app.unmount()
  })

  it('刷新挂载时恢复折叠状态并可再次展开', async () => {
    window.localStorage.setItem('pvi.sidebar.collapsed', 'true')
    const { app, container } = await mountApp()

    expect(container.querySelector('.sidebar')?.classList.contains('collapsed')).toBe(true)
    expect(container.querySelector('.brand-copy')).toBeNull()

    container.querySelector<HTMLButtonElement>('.collapse-button')?.click()
    await nextTick()
    expect(container.querySelector('.sidebar')?.classList.contains('collapsed')).toBe(false)
    expect(container.querySelector('.brand-copy')?.textContent).toContain('Phone Voice Insight')
    expect(window.localStorage.getItem('pvi.sidebar.collapsed')).toBe('false')

    app.unmount()
  })

  it('旧分析路由刷新后安全回退驾驶舱', async () => {
    const { app, container } = await mountApp('/analysis', 'ANALYST')
    await new Promise((resolve) => setTimeout(resolve, 0))
    await nextTick()

    const activeItems = Array.from(container.querySelectorAll('.nav-menu .el-menu-item.is-active'))
    expect(activeItems).toHaveLength(1)
    expect(activeItems[0]?.textContent?.trim()).toBe('手机用户声音')

    const navigationLabels = Array.from(container.querySelectorAll('.nav-menu .el-menu-item')).map(
      (item) => item.textContent?.trim(),
    )
    expect(navigationLabels).toEqual(expectedNavigationLabels)
    expect(navigationLabels).not.toContain('AI配置')

    app.unmount()
  })

  it.each(['/dashboard', '/analysis', '/data-quality'])(
    '%s 的全局 Header 不再显示开发阶段',
    async (path) => {
      const { app, container } = await mountApp(path)

      expect(container.querySelector('.phase-label')).toBeNull()

      app.unmount()
    },
  )

  it('原始数据页面使用紧凑字段完整率并隐藏用户填写地区', async () => {
    const { app, container } = await mountApp('/reviews', 'ADMIN')
    await new Promise((resolve) => setTimeout(resolve, 0))
    await nextTick()

    expect(container.textContent).toContain('发布时间完整率')
    expect(container.textContent).toContain('98.00%')
    expect(container.textContent).toContain('公开 IP 属地完整率')
    expect(container.textContent).not.toContain('用户填写地区完整率')
    expect(container.querySelector('.page-title')).not.toBeNull()
    expect(container.querySelector('.metadata-strip')).not.toBeNull()
    expect(container.querySelectorAll('.metadata-strip > span')).toHaveLength(2)

    app.unmount()
  })

  it('未配置授权时共享入口仍可点击测试并展示未执行网页请求的原因', async () => {
    const entry: SourceTarget = {
      id: 5268,
      product: null,
      product_name: '自动识别',
      name: '荣耀 Power 产品版块',
      target_type: 'PRODUCT_FORUM',
      target_url: 'https://club.honor.com/cn/forum-5268-1.html',
      external_id: '5268',
      is_active: false,
      collection_authorized: false,
      validation_status: 'UNVERIFIED',
      validated_at: null,
      validation_error_code: '',
      validation_error_message: '',
      validation_report: {},
    }
    const sources = {
      count: 1,
      next: null,
      previous: null,
      results: [
        {
          id: 1,
          code: 'HONOR_CLUB',
          name: '荣耀俱乐部',
          source_type: 'COMMUNITY' as const,
          is_active: true,
          targets: [entry],
        },
      ],
    }
    vi.mocked(getSources).mockResolvedValueOnce(sources).mockResolvedValueOnce(sources)
    vi.mocked(testSharedSourceTarget).mockResolvedValueOnce({
      valid: false,
      code: 'AUTHORIZATION_REQUIRED',
      detail: '采集授权未配置',
      report: {
        stage: '配置与 DNS 检查',
        http_checked: false,
        network_diagnostics: { dns_status: 'PUBLIC' },
      },
      target: entry,
    })
    const { app, container } = await mountApp('/collection-tasks', 'ADMIN')
    try {
      const buttons = Array.from(
        container.querySelectorAll<HTMLButtonElement>('.shared-actions button'),
      )
      const testButton = buttons.find((button) => button.textContent?.includes('测试连接'))
      const enableButton = buttons.find((button) => button.textContent?.trim() === '启用')
      expect(testButton?.disabled).toBe(false)
      expect(enableButton?.disabled).toBe(true)
      testButton?.click()
      await new Promise((resolve) => setTimeout(resolve, 0))
      await nextTick()
      expect(testSharedSourceTarget).toHaveBeenCalledWith(entry.id)
      expect(document.body.textContent).toContain('AUTHORIZATION_REQUIRED')
      expect(document.body.textContent).toContain('未执行：采集授权尚未配置')
      expect(document.body.textContent).toContain('解析成功')
    } finally {
      app.unmount()
    }
  })

  it('助手忽略历史非法日期偏好并可直接发送自然语言提问', async () => {
    const conversation: AssistantConversation = {
      id: 'conversation-test',
      title: '新对话',
      model_profile: null,
      use_default_model: true,
      model_display: '测试模型',
      status: 'IDLE',
      context: {},
      last_message_at: null,
      message_count: 0,
      created_at: '2026-12-10T00:00:00Z',
      updated_at: '2026-12-10T00:00:00Z',
    }
    vi.mocked(getAssistantConversations).mockResolvedValue([conversation])
    vi.mocked(getPagePreference).mockResolvedValueOnce({ start_date: 'all', end_date: 'invalid' })
    const { app, container } = await mountApp('/ai-assistant', 'ADMIN')
    try {
      expect(container.querySelector('.assistant-shell')).not.toBeNull()
      expect(container.querySelector('.assistant-filters .el-date-editor')).toBeNull()
      const input = container.querySelector<HTMLTextAreaElement>('.composer textarea')
      expect(input?.disabled).toBe(false)
      expect(input).not.toBeNull()
      if (!input) throw new Error('缺少聊天输入框')
      input.value = '最近7天有哪些问题？'
      input.dispatchEvent(new Event('input', { bubbles: true }))
      await nextTick()
      const send = container.querySelector<HTMLButtonElement>('.composer button')
      expect(send?.disabled).toBe(false)
      send?.click()
      await new Promise((resolve) => setTimeout(resolve, 0))
      await nextTick()
      expect(streamAssistantChat).toHaveBeenCalled()
      const payload = vi.mocked(streamAssistantChat).mock.calls.at(-1)?.[1]
      expect(payload?.content).toBe('最近7天有哪些问题？')
      expect(payload).not.toHaveProperty('start_date')
      expect(payload).not.toHaveProperty('end_date')
    } finally {
      app.unmount()
    }
  })
})
