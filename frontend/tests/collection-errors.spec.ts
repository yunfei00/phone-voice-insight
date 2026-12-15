import { describe, expect, it } from 'vitest'

import { failedThreads, isFullVerificationError } from '@/utils/collectionErrors'

describe('full verification failure links', () => {
  it('links every numeric ID in a legacy failure summary without a report', () => {
    const message = 'FULL_VERIFICATION_FAILED: unresolved=123, 456, 123'
    expect(isFullVerificationError(message)).toBe(true)
    expect(failedThreads(message).map((row) => row.url)).toEqual([
      'https://club.honor.com/cn/thread-123-1-1.html',
      'https://club.honor.com/cn/thread-456-1-1.html',
    ])
  })

  it('prefers saved details and includes IDs beyond the error summary', () => {
    const rows = failedThreads('FULL_VERIFICATION_FAILED: unresolved=123', {
      unresolved_thread_ids: ['123', '789'],
      unresolved_thread_details: [
        {
          thread_id: '123',
          thread_url: 'https://club.honor.com/cn/thread-123-2-1.html',
          title: '荣耀 Power 反馈',
          attempts: 3,
          last_error: 'HTTP_5XX',
          next_reply_page: 2,
        },
      ],
    })
    expect(rows).toHaveLength(2)
    expect(rows[0]).toMatchObject({
      id: '123',
      url: 'https://club.honor.com/cn/thread-123-2-1.html',
      title: '荣耀 Power 反馈',
      attempts: 3,
      reason: 'HTTP_5XX',
      nextReplyPage: 2,
    })
    expect(rows[1].url).toBe('https://club.honor.com/cn/thread-789-1-1.html')
  })

  it('rejects foreign hosts, unsafe URLs and nonnumeric IDs', () => {
    const rows = failedThreads('FULL_VERIFICATION_FAILED: unresolved=bad-id', {
      unresolved_thread_details: [
        { thread_id: '123', thread_url: 'javascript:alert(1)' },
        { thread_id: '456', thread_url: 'https://evil.example/cn/thread-456-1-1.html' },
        { thread_id: '789', thread_url: 'https://club.honor.com/cn/thread-456-1-1.html' },
      ],
    })
    expect(rows.map((row) => row.url)).toEqual(
      ['123', '456', '789'].map((id) => `https://club.honor.com/cn/thread-${id}-1-1.html`),
    )
    expect(failedThreads('HTTP_5XX: 123')).toEqual([])
    expect(isFullVerificationError('HTTP_5XX: 123')).toBe(false)
  })
})
