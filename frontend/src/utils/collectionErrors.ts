export interface FailedThread {
  id: string
  url: string
  title: string
  attempts?: number
  reason?: string
  nextReplyPage?: number
}

const verificationPrefix = /^FULL_VERIFICATION_FAILED:\s*unresolved=\s*/

function threadId(value: unknown): string {
  const id = typeof value === 'string' || typeof value === 'number' ? String(value) : ''
  return /^\d+$/.test(id) ? id : ''
}

function threadUrl(id: string, stored: unknown): string {
  const canonical = `https://club.honor.com/cn/thread-${id}-1-1.html`
  if (typeof stored !== 'string') return canonical
  try {
    const url = new URL(stored)
    if (
      url.protocol === 'https:' &&
      url.hostname === 'club.honor.com' &&
      !url.username &&
      !url.password &&
      !url.port &&
      new RegExp(`^/cn/thread-${id}-[1-9]\\d*-[1-9]\\d*\\.html$`).test(url.pathname)
    ) {
      return url.href
    }
  } catch {
    // Old records can contain missing or malformed URLs.
  }
  return canonical
}

export function isFullVerificationError(message: string): boolean {
  return verificationPrefix.test(message)
}

export function failedThreads(
  message: string,
  report?: Record<string, unknown>,
): FailedThread[] {
  const rows = new Map<string, FailedThread>()
  function add(value: unknown, detail?: Record<string, unknown>): void {
    const id = threadId(value)
    if (!id || rows.has(id)) return
    rows.set(id, {
      id,
      url: threadUrl(id, detail?.thread_url),
      title: typeof detail?.title === 'string' ? detail.title : '',
      attempts: typeof detail?.attempts === 'number' ? detail.attempts : undefined,
      reason: typeof detail?.last_error === 'string' ? detail.last_error : undefined,
      nextReplyPage:
        typeof detail?.next_reply_page === 'number' ? detail.next_reply_page : undefined,
    })
  }
  if (Array.isArray(report?.unresolved_thread_details)) {
    for (const item of report.unresolved_thread_details) {
      if (item && typeof item === 'object' && !Array.isArray(item)) {
        const detail = item as Record<string, unknown>
        add(detail.thread_id, detail)
      }
    }
  }
  if (Array.isArray(report?.unresolved_thread_ids)) {
    for (const id of report.unresolved_thread_ids) add(id)
  }
  if (isFullVerificationError(message)) {
    for (const id of message.replace(verificationPrefix, '').split(',')) add(id.trim())
  }
  return [...rows.values()]
}
