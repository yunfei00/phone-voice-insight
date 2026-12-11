import { describe, expect, it } from 'vitest'

import {
  checkpointProgress,
  collectionReportText,
  collectionStatusLabels,
  collectionTypeLabels,
} from '@/utils/collectionDisplay'

describe('采集任务中文展示', () => {
  it('两个共享版块共用中文列表进度', () => {
    const checkpoint = {
      phase: 'discovery',
      next_topic_page: 12,
      expected_topic_pages: 50,
      scanned_topic_pages: 11,
      topic_page_count_reliable: true,
    }
    expect(checkpointProgress(checkpoint)).toBe(
      '下一列表页：12 · 已扫描列表页数：11 · 预计列表总页数：50',
    )
    expect(checkpointProgress(checkpoint)).not.toContain('next_topic_page')
    expect(checkpoint.next_topic_page).toBe(12)
  })

  it('显示当前帖子、回复页和列表页，并跳过空字段', () => {
    expect(
      checkpointProgress({
        phase: 'collection',
        current_thread_id: '30314233',
        next_reply_page: 3,
        topic_page: 9,
      }),
    ).toBe('当前帖子编号：30314233 · 下一回复页：3 · 列表页码：9')
    expect(checkpointProgress({ current_thread_id: '', next_topic_page: 2 })).toBe('下一列表页：2')
  })

  it('翻译任务类型、状态及嵌套完整性报告，不改变原始数据', () => {
    expect(collectionStatusLabels.RUNNING).toBe('采集中')
    expect(collectionTypeLabels.FULL).toBe('全量采集')
    const report = {
      phase: 'verification',
      completion_verified: false,
      unresolved_thread_details: [{ thread_id: '123', next_reply_page: 2 }],
      skip_reason: 'UNCHANGED_REPLY_COUNT',
    }
    const displayed = JSON.parse(collectionReportText(report))
    expect(displayed).toEqual({
      执行阶段: '校验采集完整性',
      完整性验证通过: '否',
      未解决帖子明细: [{ 帖子编号: '123', 下一回复页: 2 }],
      跳过原因: '回复数量未变化',
    })
    expect(report.completion_verified).toBe(false)
  })
})
