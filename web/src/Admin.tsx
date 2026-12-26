import { useState, type FormEvent } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Check, ChevronRight, Plus, ShieldCheck } from 'lucide-react'
import { path, stamp, useAction, useList, useLoad, write, type Row } from './api'
import { Alert, Badge, Dialog, Empty, Field, Load, Metrics, Note, Tabs, Title } from './ui'
import { GenerationService } from './Generation'
import { RetentionPreview } from './RetentionPreview'

const permissions: Record<string, string> = {
  read: '阅读',
  manage: '维护',
  publish: '发布',
  download: '下载',
  delete: '删除',
}
const promptsByRole: Record<string, string> = {
  retrieval: '知识检索 Agent',
  business: '业务 Agent',
  review: '审核 Agent',
}
const option = (s: Row) => s.subject_type + ':' + s.subject_id
const value = (v: unknown): string =>
  Array.isArray(v)
    ? v.map(value).join('、') || '无'
    : v === true
      ? '允许'
      : v === false
        ? '无'
        : typeof v === 'object' && v
          ? Object.entries(v)
              .map(([k, x]) => k + ' ' + value(x))
              .join('，')
          : permissions[String(v)] || String(v ?? '—')
function AdminTabs() {
  return (
    <Tabs
      items={[
        ['/admin/access', '授权管理'],
        ['/admin/connections', '模型与工具'],
        ['/admin/prompts', '提示词版本'],
      ]}
    />
  )
}
export function Access() {
  const rules = useLoad('/access/rules')
  const [preview, setPreview] = useState<Row>()
  const [change, setChange] = useState<Row>()
  const [scope, filter] = useState('')
  const action = useAction()
  const { subjects = [], bases = [], items = [] } = rules.data || {}
  const filtered: Row[] = items.filter((r: Row) => !scope || r.kb_id === scope)
  const name = (key: string) => subjects.find((s: Row) => option(s) === key)?.name || key
  const title = (id: string) => bases.find((b: Row) => b.kb_id === id)?.name || id
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const data = new FormData(e.currentTarget)
    const subject = subjects.find((s: Row) => option(s) === data.get('subject'))
    if (!subject) return
    const fields = {
      subject_type: subject.subject_type,
      subject_id: subject.subject_id,
      kb_id: data.get('kb_id'),
      action: data.get('action'),
      effect: data.get('effect'),
    }
    setChange(undefined)
    action.run(
      () => write('/access/previews', fields),
      (preview) => setPreview({ ...preview, fields }),
    )
  }
  function apply() {
    action.run(
      () =>
        write('/access/changes', {
          preview_id: preview?.preview_id,
          scope_revision: preview?.scope_revision,
        }),
      (record) => {
        setChange(record)
        setPreview(undefined)
        rules.reload()
      },
      () => {
        setPreview(undefined)
        rules.reload()
      },
    )
  }
  return (
    <div className="page stack">
      <Title section={4} title="授权管理" sub="按用户或部门调整知识库权限" />
      <AdminTabs />
      <Load state={rules} />
      {rules.data && (
        <>
          <form className="panel stack" onSubmit={submit}>
            <div className="between">
              <h2>调整授权</h2>
              <small>范围版本 {rules.data.scope_revision}</small>
            </div>
            <div className="grid2">
              <Field name="用户或部门">
                <select required name="subject">
                  {subjects.map((s: Row) => (
                    <option key={option(s)} value={option(s)}>
                      {s.subject_type === 'department' ? '部门' : '用户'} · {s.name}
                    </option>
                  ))}
                </select>
              </Field>
              <Field name="知识库">
                <select required name="kb_id">
                  {bases.map((b: Row) => (
                    <option key={b.kb_id} value={b.kb_id}>
                      {b.name}
                    </option>
                  ))}
                </select>
              </Field>
              <Field name="操作权限">
                <select name="action">
                  {Object.entries(permissions).map(([key, n]) => (
                    <option key={key} value={key}>
                      {n}
                    </option>
                  ))}
                </select>
              </Field>
              <Field name="变更方式">
                <select name="effect">
                  <option value="allow">新增授权</option>
                  <option value="remove">移除授权</option>
                </select>
              </Field>
            </div>
            <div className="between">
              <small>提交前必须先核对变更范围。</small>
              <button className="primary" disabled={action.busy}>
                <ShieldCheck />
                预览影响
              </button>
            </div>
            <Alert error={action.error} />
            {change && (
              <Note>
                变更号 {change.change_id} · 状态 {change.status} · 范围版本 {change.scope_revision}
              </Note>
            )}
          </form>
          <section className="panel stack">
            <div className="between">
              <h2>当前规则</h2>
              <select aria-label="按知识库筛选" value={scope} onChange={(e) => filter(e.target.value)}>
                <option value="">所有知识库</option>
                {bases.map((b: Row) => (
                  <option key={b.kb_id} value={b.kb_id}>
                    {b.name}
                  </option>
                ))}
              </select>
            </div>
            {!filtered.length ? (
              <Empty>当前范围没有授权规则</Empty>
            ) : (
              <div className="tableWrap">
                <table>
                  <thead>
                    <tr>
                      <th>主体</th>
                      <th>知识库</th>
                      <th>权限</th>
                      <th>效果</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filtered.map((r) => (
                      <tr key={r.rule_id}>
                        <td>{name(option(r))}</td>
                        <td>{title(r.kb_id)}</td>
                        <td>{permissions[r.action] || r.action}</td>
                        <td>
                          <Badge value={r.effect === 'allow' ? 'active' : 'blocked'}>
                            {r.effect === 'allow' ? '允许' : '拒绝'}
                          </Badge>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
      {preview && (
        <Dialog title="核对授权变更" close={() => setPreview(undefined)}>
          <strong>
            {name(option(preview.fields))} · {title(preview.fields.kb_id)} ·{' '}
            {permissions[preview.fields.action]}
          </strong>
          <dl className="facts">
            <div>
              <dt>变更前</dt>
              <dd>{value(preview.before)}</dd>
            </div>
            <div>
              <dt>变更后</dt>
              <dd>{value(preview.after)}</dd>
            </div>
            <div>
              <dt>影响用户</dt>
              <dd>{value(preview.affected_users)}</dd>
            </div>
            <div>
              <dt>预览到期</dt>
              <dd>{stamp(preview.expires_at)}</dd>
            </div>
          </dl>
          <button disabled={action.busy} className="primary" onClick={apply}>
            {preview.fields.effect === 'allow' ? '确认新增授权' : '确认移除授权'}
          </button>
        </Dialog>
      )}
    </div>
  )
}
const contentText = (row?: Row) =>
  typeof row?.content === 'string' ? row.content : JSON.stringify(row?.content ?? {}, null, 2)
export function Versions({ prompts = false }: { prompts?: boolean }) {
  const { role = 'retrieval' } = useParams()
  const [selection, select] = useState('')
  const [draft, edit] = useState<string>()
  const [confirm, setConfirm] = useState<Row>()
  const [saved, setSaved] = useState('')
  const action = useAction()
  const query = prompts ? '/prompts/' + path(role) : '/connections'
  const list = useList(query + (prompts ? '/versions' : ''))
  const all = list.data?.items || []
  const ids = Array.from(new Set(all.map((row) => row.id)))
  const id = ids.includes(selection) ? selection : ids[0]
  const rows = all.filter((row) => prompts || row.id === id).sort((a, b) => b.version - a.version)
  const active = rows.find((row) => row.active)
  const latest = rows[0]
  const endpoint = prompts ? query : query + '/' + path(id)
  function save() {
    action.run(
      () => write(endpoint + '/versions', { content: draft, parent_version: latest.version }),
      () => {
        list.reload()
        edit(undefined)
        setSaved('新版本已保存，当前生效版本未改变。')
      },
      list.reload,
    )
  }
  function activate() {
    action.run(
      () =>
        write(endpoint + '/activate', {
          version: confirm?.version,
          expected_version: active?.version ?? 0,
        }),
      () => {
        list.reload()
        setConfirm(undefined)
        setSaved('已切换生效版本。')
      },
      () => {
        setConfirm(undefined)
        list.reload()
      },
    )
  }
  return (
    <div className="page stack">
      <Title
        section={4}
        title={prompts ? '提示词版本' : '模型与工具'}
        sub={
          prompts
            ? '每轮保留所用提示词版本，新版本从下一轮生效。'
            : '外部模型状态由服务端控制，以下本地配置不改变外发权限。'
        }
      />
      <AdminTabs />
      {!prompts && <><GenerationService /><Operations /><RetentionPreview /></>}
      <Load state={list} />
      {!prompts && <h2>本地配置版本</h2>}
      <div className="between">
        {prompts ? (
          <div className="segmented">
            {Object.entries(promptsByRole).map(([key, name]) => (
              <Link className={role === key ? 'active' : ''} key={key} to={'/admin/prompts/' + key}>
                {name}
              </Link>
            ))}
          </div>
        ) : (
          !!ids.length && (
            <select
              aria-label="模型或工具"
              value={id}
              onChange={(e) => {
                select(e.target.value)
                setSaved('')
              }}
            >
              {ids.map((key) => (
                <option key={key} value={key}>
                  {all.find((row) => row.id === key)?.name}
                </option>
              ))}
            </select>
          )
        )}
        {latest && (
          <button className="primary" onClick={() => edit(contentText(latest))}>
            <Plus />
            保存新版本
          </button>
        )}
      </div>
      {saved && <Note>{saved}</Note>}
      {draft === undefined && <Alert error={action.error} />}
      {list.data && !rows.length && <Empty>暂无配置版本</Empty>}
      {rows.map((row) => (
        <article className="panel stack" key={row.config_id}>
          <div className="between">
            <div className="row">
              <h2>
                {row.name} · v{row.version}
              </h2>
              {row.active && <Badge value="active">{prompts ? '已生效' : '当前本地版本'}</Badge>}
            </div>
            {!row.active && (
              <button onClick={() => setConfirm(row)}>
                {active && row.version < active.version ? '回滚到此版本' : '启用此版本'}
                <ChevronRight />
              </button>
            )}
          </div>
          <pre>{contentText(row)}</pre>
        </article>
      ))}
      {draft !== undefined && latest && (
        <Dialog title="保存新版本" close={() => edit(undefined)}>
          <small>基于 v{latest.version} 编辑，请勿填写密钥或真实个人信息。</small>
          {prompts && (
            <small>
              已审核问答仅使用预设指令。检索可写【原文优先】或【结论优先】，业务可写【金额优先】或【时限优先】，审核可写【严格核对】。其他文字作为本地说明。
            </small>
          )}
          <Field name={prompts ? '提示词' : '配置内容'}>
            <textarea value={draft} rows={10} onChange={(e) => edit(e.target.value)} />
          </Field>
          <Alert error={action.error} />
          <button
            className="primary"
            disabled={!draft.trim() || draft === contentText(latest) || action.busy}
            onClick={save}
          >
            保存，不启用
          </button>
        </Dialog>
      )}
      {confirm && (
        <Dialog title="确认切换版本" close={() => setConfirm(undefined)}>
          <Note warn>
            {confirm.name} 将从 {active ? 'v' + active.version : '未启用'} 切换至 v{confirm.version}。
          </Note>
          <pre>{contentText(confirm)}</pre>
          <button className="primary" disabled={action.busy} onClick={activate}>
            <Check />
            确认切换
          </button>
        </Dialog>
      )}
    </div>
  )
}

function Operations() {
  const info = useLoad('/operations/health')
  const data = info.data
  const signal: Record<string, string> = {
    low_volume: '样本不足，暂不判断趋势',
    alert: '连续两窗失败率达到 5%，请核查故障',
    observe: '存在失败，请复核',
    clear: '两窗未出现系统失败',
  }
  return (
    <section className="panel stack">
      <div className="between">
        <h2>运行监测</h2>
        <button className="ghost" disabled={info.loading} onClick={info.reload}>刷新监测</button>
      </div>
      <Load state={info} />
      {data && <>
        <Metrics items={[
          ['问答排队', data.current.queued],
          ['处理与审核中', data.current.active],
          ['超期未完成', data.current.overdue],
          ['待处理及入库中', data.current.ingest],
        ]} />
        <Note warn={data.signal === 'alert' || data.current.overdue > 0}>
          {signal[data.signal]} · 模型费用待确认 {data.current.unconfirmed} 笔
        </Note>
        {data.windows.map((w: Row) => (
          <div className="between listRow" key={w.start_at}>
            <strong>{stamp(w.start_at)} 起 5 分钟</strong>
            <small>完成 {w.finished} · 失败 {w.failed} · 仅原文 {w.sources_only} · 部分回答 {w.partial} · P95 {w.p95_ms == null ? '—' : w.p95_ms + ' ms'}</small>
          </div>
        ))}
        <small>统计最近两个完整窗口，每窗至少 20 个有效终态才判断趋势。主动取消或被新提问替换的请求单列在追踪中。</small>
      </>}
    </section>
  )
}
