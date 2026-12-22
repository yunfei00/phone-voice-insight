import { createApp, nextTick } from 'vue'
import ElementPlus from 'element-plus'
import { it, expect, vi } from 'vitest'
import AnswerActions from '@/components/assistant/AnswerActions.vue'
import AssistantBenchmark from '@/components/assistant/AssistantBenchmark.vue'
import AssistantMarkdown from '@/components/assistant/AssistantMarkdown.vue'
import api from '@/api/client'
vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }))
it('renders ordered steps without rendering HTML supplied by a model', () => {
  const root = document.createElement('div')
  const app = createApp(AssistantMarkdown, { content: '1. 核对范围\n2. <img src=x>' })
  app.mount(root)
  expect(root.textContent).toContain('2.')
  expect(root.querySelector('img')).toBeNull()
  app.unmount()
})
it('records the current answer rating and retries the latest question', async () => {
  const root = document.createElement('div')
  const retry = vi.fn()
  vi.mocked(api.post).mockResolvedValue({ data: { value: 'up', reason: '' } })
  const app = createApp(AnswerActions, {
    message: { id: 'ans', content: 'OK' },
    conversation: 'conv',
    latest: true,
    disabled: false,
    onRetry: retry,
  })
  app.use(ElementPlus)
  app.mount(root)
  const buttons = [...root.querySelectorAll('button')]
  buttons.find((x) => x.textContent === '满意')?.click()
  await Promise.resolve()
  await nextTick()
  expect(api.post).toHaveBeenCalledWith('/assistant/conversations/conv/rate/', {
    message: 'ans',
    value: 'up',
    reason: '',
  })
  expect(root.querySelector('[aria-pressed=true]')?.textContent).toBe('满意')
  buttons.find((x) => x.textContent === '重新回答')?.click()
  expect(retry).toHaveBeenCalledOnce()
  app.unmount()
})
it('does not launch paid evaluations on mount or open', async () => {
  vi.clearAllMocks()
  vi.mocked(api.get).mockResolvedValue({
    data: { models: [], runs: [], products: [], ratings: [] },
  })
  const root = document.createElement('div')
  const app = createApp(AssistantBenchmark)
  app.use(ElementPlus)
  app.mount(root)
  expect(api.get).not.toHaveBeenCalled()
  root.querySelector('button')?.click()
  await nextTick()
  expect(api.get).toHaveBeenCalledOnce()
  expect(api.post).not.toHaveBeenCalled()
  app.unmount()
})
