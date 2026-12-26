import { useLayoutEffect, useId, useRef, useState, type ReactNode } from 'react'
import { CheckCircle2, CircleAlert, Inbox, LoaderCircle, RefreshCw, X } from 'lucide-react'
import { NavLink } from 'react-router-dom'
import { ApiError, path, useLoad } from './api'

export const roles: Record<string, string> = {
  employee: '普通员工',
  maintainer: '知识维护员',
  admin: '系统管理员',
  restricted: '受限员工',
  evaluator: '评测员',
}
const labels: Record<string, string> = {
  partial: '部分通过',
  sources_only: '仅展示来源',
  superseded: '已被替代',
  cleanup_pending: '待核实清理',
  cleaning: '清理中',
  cleared: '已清理',
  queued: '排队中',
  running: '运行中',
  processing: '处理中',
  failed: '失败',
  ready_for_publish: '待发布',
  cancelled: '已取消',
  scheduled: '待生效',
  active: '已生效',
  expired: '已过期',
  replaced: '已替换',
  completed: '已完成',
  unverified: '未验证',
  passed: '通过',
  pending: '待处理',
  adopted: '已采纳',
  rejected: '已驳回',
  needs_info: '待补充',
  approved: '审核通过',
  refused: '证据不足',
  blocked: '已阻断',
  draft: '草稿',
  inactive: '未启用',
  disabled: '已停用',
  enabled: '已启用',
  reviewing: '审核中',
  ready: '就绪',
  published: '已发布',
  deleted: '已删除',
  conflict: '存在冲突',
  succeeded: '成功',
  success: '成功',
  skipped: '已跳过',
  not_applicable: '不适用',
  insufficient: '证据不足',
  clarification: '待补充',
  not_run: '未运行',
  untested: '未验证',
  restricted: '受限',
  error: '异常',
  pending_review: '待审核',
  ok: '成功',
  timeout: '超时待核',
  rate_limited: '限流',
  unknown: '待核实',
  reserved: '已预留',
  invalid_response: '响应无效',
  budget_exceeded: '预算不足',
  auth_failed: '模型认证失败',
  insufficient_balance: '服务商余额不足',
  http_error: '服务商响应异常',
  model_mismatch: '返回模型不符',
  usage_unknown: '用量待核实',
  truncated: '回答被截断',
  invalid_output: '输出校验失败',
  denied: '调用被拒绝',
  too_large: '输入超限',
  audit_unavailable: '审计不可用',
  duplicate: '重复请求',
  transport_error: '连接异常',
  access_changed: '访问范围已变化',
}
export const label = (value: string) => labels[value] || value || '—'
export function Badge({ value, children }: { value: string; children?: ReactNode }) {
  const tone = [
    'active',
    'passed',
    'approved',
    'completed',
    'success',
    'published',
    'enabled',
    'adopted',
    'succeeded',
    'ok',
    'ready',
  ].includes(value)
    ? 'good'
    : [
          'rejected',
          'error',
          'failed',
          'blocked',
          'conflict',
          'invalid_response',
          'auth_failed',
          'insufficient_balance',
          'http_error',
          'model_mismatch',
          'truncated',
          'invalid_output',
          'denied',
          'too_large',
          'audit_unavailable',
          'transport_error',
          'access_changed',
        ].includes(value)
      ? 'bad'
      : ['queued', 'running', 'processing', 'reviewing'].includes(value)
        ? 'info'
        : [
              'pending',
              'ready_for_publish',
              'scheduled',
              'unverified',
              'needs_info',
              'refused',
              'insufficient',
              'clarification',
              'timeout',
              'unknown',
              'usage_unknown',
              'rate_limited',
              'budget_exceeded',
              'reserved',
            ].includes(value)
          ? 'warn'
          : 'muted'
  return <span className={'badge ' + tone}>{children || label(value)}</span>
}
export function Title({
  section,
  title,
  sub,
  children,
}: {
  section: number
  title: ReactNode
  sub?: ReactNode
  children?: ReactNode
}) {
  return (
    <div className="title">
      <div className="row">
        <img width={52} height={52} src={'/section-' + section + '.svg'} alt="" />
        <div>
          <h1>{title}</h1>
          {sub && <div className="sub">{sub}</div>}
        </div>
      </div>
      {children && <div className="actions">{children}</div>}
    </div>
  )
}
export function Metrics({ items }: { items: [string, ReactNode][] }) {
  return (
    <div className="metrics">
      {items.map(([name, value]) => (
        <div key={name}>
          <div className="sub">{name}</div>
          <strong>{value ?? '—'}</strong>
        </div>
      ))}
    </div>
  )
}
export function Tabs({ items }: { items: [string, string][] }) {
  return (
    <nav className="tabs">
      {items.map(([link, name]) => (
        <NavLink key={link} to={link}>
          {name}
        </NavLink>
      ))}
    </nav>
  )
}
function Receipt({ id, operation }: { id: string; operation: string }) {
  const [query, setQuery] = useState(false)
  const lookup = useLoad(query ? '/requests/' + path(id) + '?operation=' + path(operation) : null)
  const verified =
    lookup.data?.request_id === id &&
    lookup.data.operation === operation &&
    lookup.data.status === 'completed'
  return (
    <div>
      <small>请求号 {id}</small>
      {verified ? (
        <small>服务已确认此请求。请刷新后核对最新状态。</small>
      ) : (
        <>
          {lookup.error && <small>暂时未查到回执，请稍后再核对。</small>}
          <button
            className="ghost"
            type="button"
            disabled={lookup.loading}
            onClick={() => (query ? lookup.reload() : setQuery(true))}
          >
            核对原请求
          </button>
        </>
      )}
    </div>
  )
}
export function Alert({ error, retry }: { error?: Error; retry?: () => void }) {
  if (!error) return null
  return (
    <div role="alert" className="notice bad">
      <CircleAlert size={18} />
      <div>
        {error.message}
        {error instanceof ApiError && error.requestId && error.operation && (
          <Receipt key={error.requestId} id={error.requestId} operation={error.operation} />
        )}
      </div>
      {retry && (
        <button className="ghost" onClick={retry}>
          <RefreshCw />
          重试
        </button>
      )}
    </div>
  )
}
export function Note({ children, warn = false }: { children: ReactNode; warn?: boolean }) {
  return (
    <div role="status" className={'notice ' + (warn ? 'warn' : 'good')}>
      {warn ? <CircleAlert /> : <CheckCircle2 />}
      <div>{children}</div>
    </div>
  )
}
export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="empty">
      <Inbox />
      {children}
    </div>
  )
}
export function Load({ state }: { state: { error?: Error; loading: boolean; reload: () => void } }) {
  return state.loading ? (
    <div className="empty" role="status">
      <LoaderCircle className="spin" />
      正在加载
    </div>
  ) : (
    <Alert error={state.error} retry={state.reload} />
  )
}
export function Dialog({
  title,
  close,
  children,
  side = false,
}: {
  title: string
  close: () => void
  children: ReactNode
  side?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const id = useId()
  useLayoutEffect(() => {
    const el = ref.current!
    const opener = document.activeElement
    el.showModal()
    // Close while the dialog is still mounted so native focus restoration can run.
    return () => {
      el.close()
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true })
    }
  }, [])
  return (
    <dialog
      className={side ? 'drawer' : ''}
      ref={ref}
      aria-labelledby={id}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
    >
      <header className="between">
        <h2 id={id}>{title}</h2>
        <button title="关闭" className="icon" onClick={close}>
          <X />
        </button>
      </header>
      <div className="dialogBody stack">{children}</div>
    </dialog>
  )
}
export function Field({ name, children }: { name: string; children: ReactNode }) {
  return (
    <label className="field">
      <span>{name}</span>
      {children}
    </label>
  )
}
export function Pager({
  count,
  page,
  set,
  size = 10,
}: {
  count: number
  page: number
  set: (n: number) => void
  size?: number
}) {
  if (count <= size) return null
  return (
    <div className="actions pager">
      <span>
        共 {count} 条 · 第 {page + 1} / {Math.ceil(count / size)} 页
      </span>
      <button disabled={!page} onClick={() => set(page - 1)}>
        上一页
      </button>
      <button disabled={(page + 1) * size >= count} onClick={() => set(page + 1)}>
        下一页
      </button>
    </div>
  )
}
