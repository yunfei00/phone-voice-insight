import { createApp, nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'

const chart = vi.hoisted(() => ({
  setOption: vi.fn(),
  on: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
}))
vi.mock('echarts', () => ({
  init: vi.fn(() => chart),
}))

import * as echarts from 'echarts'
import AssistantChart from '@/components/assistant/AssistantChart.vue'

describe('AssistantChart', () => {
  let app: ReturnType<typeof createApp> | undefined
  let container: HTMLDivElement | undefined

  afterEach(() => {
    app?.unmount()
    container?.remove()
    app = undefined
    container = undefined
    vi.clearAllMocks()
  })

  it('renders a validated line chart from a structured chart spec', async () => {
    container = document.createElement('div')
    document.body.appendChild(container)
    app = createApp(AssistantChart, {
      spec: {
        type: 'chart',
        version: 1,
        chart_id: 'feedback-trends',
        chart_type: 'line',
        title: '用户反馈趋势',
        x_axis: { type: 'category', data: ['2026-12-01', '2026-12-02'] },
        y_axis: { type: 'value', name: '反馈数量' },
        series: [{ name: '有效反馈', type: 'line', data: [12, 18] }],
      },
    })
    app.mount(container)
    await nextTick()

    expect(echarts.init).toHaveBeenCalledOnce()
    expect(chart.setOption).toHaveBeenCalledWith(
      expect.objectContaining({
        title: expect.objectContaining({ text: '用户反馈趋势' }),
        series: [expect.objectContaining({ name: '有效反馈', data: [12, 18] })],
      }),
      true,
    )
    expect(container.querySelector('[role="img"]')?.getAttribute('aria-label')).toBe('用户反馈趋势')
  })

  it('disposes the chart when the component is unmounted', async () => {
    container = document.createElement('div')
    document.body.appendChild(container)
    app = createApp(AssistantChart, {
      spec: {
        type: 'chart',
        version: 1,
        chart_id: 'feedback-trends',
        chart_type: 'line',
        title: '趋势',
        series: [{ name: '反馈', data: [1] }],
      },
    })
    app.mount(container)
    await nextTick()
    app.unmount()
    app = undefined
    expect(chart.dispose).toHaveBeenCalledOnce()
  })
})
