import { createContext, useContext, useEffect, useRef, useState } from 'react'

export type Row = Record<string, any>
export type Account = {
  user_id: string
  name: string
  role: string
  scope_revision: string | number
  permissions: string[]
}
export type List = { items: Row[]; total?: number; next_cursor?: string }
export const Auth = createContext<Account>(null!)
export const useUser = () => useContext(Auth)
export const base = '/api/v1'
export const path = (id: unknown) => encodeURIComponent(String(id))
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public requestId?: string,
    public operation?: string,
  ) {
    super(message)
  }
}

// Only operations persisted by the API can be reconciled after a lost response.
function operationFor(url: string, method: string) {
  const key = url.replace(
    /\/(sessions|turns|drafts|messages|knowledge-bases|documents|jobs|versions|datasets|cases|runs|feedback|connections|prompts)\/[^/]+/g,
    '/$1/:id',
  )
  const names: Record<string, string> = {
    '/sessions': 'session',
    '/sessions/:id/messages': 'message',
    '/turns/:id/cancel': 'cancel',
    '/drafts/:id': 'draft',
    '/knowledge-bases': 'base_create',
    '/knowledge-bases/:id': 'base_edit',
    '/knowledge-bases/:id/documents': 'document_upload',
    '/documents/:id': method === 'DELETE' ? 'document_delete' : 'document_category',
    '/documents/:id/deletion-preview': 'deletion_preview',
    '/jobs/:id/cancel': 'job_cancel',
    '/jobs/:id/retry': 'job_retry',
    '/versions/:id/publish': 'version_publish',
    '/versions/:id/export-policy': 'export_policy',
    '/datasets': 'dataset',
    '/datasets/:id/versions': 'dataset_version',
    '/evaluations/runs': 'evaluation_run',
    '/evaluations/runs/:id/cases/:id/reviews': 'case_review',
    '/messages/:id/feedback': 'feedback',
    '/feedback/:id/review': 'feedback_review',
    '/feedback/:id/retests': 'retest',
    '/access/previews': 'preview',
    '/access/changes': 'access_change',
    '/connections/:id/versions': 'config_version',
    '/connections/:id/activate': 'config_activate',
    '/prompts/:id/versions': 'config_version',
    '/prompts/:id/activate': 'config_activate',
  }
  return names[key]
}

async function call<T>(
  url: string,
  method: string,
  body?: Row | FormData,
  signal?: AbortSignal,
): Promise<T> {
  const operation = method === 'GET' ? undefined : operationFor(url, method)
  const requestId = operation
    ? body instanceof FormData
      ? String(body.get('request_id'))
      : body?.request_id
    : undefined
  let response: Response
  try {
    response = await fetch(base + url, {
      method,
      signal,
      credentials: 'same-origin',
      cache: 'no-store',
      headers: body && !(body instanceof FormData) ? { 'Content-Type': 'application/json' } : {},
      body: body instanceof FormData ? body : body ? JSON.stringify(body) : undefined,
    })
  } catch (e) {
    if (signal?.aborted) throw e
    throw new ApiError(
      0,
      requestId ? '回执未知，请先核对原请求，避免重复提交。' : '无法连接到服务，请检查网络。',
      requestId,
      operation,
    )
  }
  const data = await response.json().catch(() => null)
  if (response.status === 401 && !url.startsWith('/auth/') && url !== '/me')
    window.dispatchEvent(new Event('expired'))
  if (!response.ok || (!data && response.status !== 204)) {
    const detail = data?.detail ?? data?.error ?? data?.message
    const label = typeof detail === 'string' ? detail : detail?.message
    throw new ApiError(
      response.status,
      label ||
        (
          {
            401: '请重新登录',
            403: '当前身份无权查看该内容。',
            404: '记录不存在或已失效。',
            409: '记录已更新，请刷新后重试。',
            422: '请检查输入内容。',
          } as Record<number, string>
        )[response.status] ||
        '服务暂不可用，请稍后重试。',
      response.status >= 500 || response.ok ? requestId : undefined,
      operation,
    )
  }
  return data as T
}
export const read = <T = Row>(url: string, signal?: AbortSignal) => call<T>(url, 'GET', undefined, signal)
export function write<T = Row>(url: string, body: Row | FormData = {}, method = 'POST') {
  if (body instanceof FormData) {
    body.set('request_id', crypto.randomUUID())
    return call<T>(url, method, body)
  }
  return call<T>(url, method, { request_id: crypto.randomUUID(), ...body })
}
type Snapshot<T> = { url: string; data?: T; error?: Error }
export function useLoad<T = Row>(url?: string | null, watch?: (value: T) => boolean) {
  const [version, refresh] = useState(0)
  const [state, update] = useState<Snapshot<T>>({ url: '' })
  const poll = useRef(watch)
  poll.current = watch
  useEffect(() => {
    if (!url) {
      update({ url: '' })
      return
    }
    const controller = new AbortController()
    let timer: number | undefined
    async function load(endpoint: string) {
      try {
        const data = await read<T>(endpoint, controller.signal)
        if (controller.signal.aborted) return
        update({ url: endpoint, data })
        if (poll.current?.(data)) timer = window.setTimeout(() => load(endpoint), 1400)
      } catch (e) {
        if (!controller.signal.aborted) update({ url: endpoint, error: e as Error })
      }
    }
    void load(url)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [url, version])
  const { data, error } = state.url === url ? state : { data: undefined, error: undefined }
  return { data, error, loading: !!url && !data && !error, reload: () => refresh((n) => n + 1) }
}
export const useList = (url?: string | null, poll?: (value: List) => boolean) => useLoad<List>(url, poll)
export function useAction() {
  const [error, setError] = useState<ApiError>()
  const [busy, setBusy] = useState(false)
  const live = useRef(true)
  const locked = useRef(false)
  useEffect(() => {
    live.current = true
    return () => {
      live.current = false
    }
  }, [])
  async function run<T>(
    work: () => Promise<T>,
    success?: (data: T) => void,
    failed?: (error: ApiError) => void,
  ) {
    if (locked.current) return
    locked.current = true
    setBusy(true)
    setError(undefined)
    try {
      const value = await work()
      if (live.current) success?.(value)
    } catch (e) {
      if (live.current) {
        setError(e as ApiError)
        failed?.(e as ApiError)
      }
    } finally {
      locked.current = false
      if (live.current) setBusy(false)
    }
  }
  return { busy: busy || !!error?.requestId, error, run, clear: () => setError(undefined) }
}
export const ongoing = (row: Row) =>
  ['queued', 'processing', 'running', 'reviewing', 'pending_review'].includes(row.status)
export const percent = (n?: number | null) =>
  n == null ? '—' : (100 * n).toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + '%'
export const stamp = (stamp?: string) =>
  stamp
    ? new Date(stamp).toLocaleString('zh-CN', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
    : '—'
