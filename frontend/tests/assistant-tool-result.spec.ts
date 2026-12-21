import ElementPlus from 'element-plus'
import { createApp, nextTick } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import AssistantToolResult from '@/components/assistant/AssistantToolResult.vue'

describe('AssistantToolResult product schemas', () => {
  let app: ReturnType<typeof createApp> | undefined
  let container: HTMLDivElement | undefined

  async function render(result: Record<string, unknown>) {
    container = document.createElement('div')
    document.body.appendChild(container)
    app = createApp(AssistantToolResult, { result })
    app.use(ElementPlus)
    app.mount(container)
    await nextTick()
    await nextTick()
    return container.textContent || ''
  }

  afterEach(() => {
    app?.unmount()
    container?.remove()
  })

  it('uses directory fields without inventing analysis metrics', async () => {
    const content = await render({
      products: [
        { id: 1, name: '荣耀 Power2', brand__name: '荣耀', post_count: 23 },
        { id: 2, name: '荣耀 Power', brand__name: '荣耀', post_count: 0 },
        { id: 3, name: '其他手机', brand__name: '其他' },
      ],
    })
    expect(content).toContain('荣耀 Power2')
    expect(content).toContain('荣耀 Power')
    expect(content).toContain('帖子数')
    expect(content).toContain('23')
    expect(content).toContain('—')
    expect(content).not.toContain('有效反馈')
    expect(content).not.toContain('AI 已分析')
    expect(content).not.toContain('明确问题')
  })

  it('keeps real comparison metrics, including zero and missing values', async () => {
    const content = await render({
      products: [{ product_name: '荣耀 Power2', overview: { valid_feedback: 23, ai_analyzed: 0 } }],
    })
    expect(content).toContain('荣耀 Power2')
    expect(content).toContain('23')
    expect(content).toContain('0')
    expect(content).toContain('—')
    expect(content).toContain('AI 已分析')
    expect(content).not.toContain('帖子数')
  })

  it('shows actual filtered severe issue rows even without a model summary', async () => {
    const content = await render({
      issues: [{ name: '移动网络断连', severity: 'HIGH', feedback_count: 3 }],
      meta: { min_severity: 'HIGH', total_issue_count: 2, returned_issue_count: 1 },
    })
    expect(content).toContain('移动网络断连')
    expect(content).toContain('严重程度')
    expect(content).toContain('反馈数')
    expect(content).toContain('共 2 个问题，当前展示 1 个')
  })
})
