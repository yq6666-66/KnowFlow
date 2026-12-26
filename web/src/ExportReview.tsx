import { useState } from 'react'
import { ShieldCheck } from 'lucide-react'
import { path, stamp, useAction, useLoad, write, type Row } from './api'
import { modelNames } from './Generation'
import { Alert, Dialog, Load, Note, Pager } from './ui'
import './export-review.css'

type Rule = { scope_id: string; model: string; effect: 'allow' | 'deny' }
type Scope = {
  id: string
  kind: 'version' | 'section' | 'sheet'
  label: string
  count: number
  blocked: number
  first_locator?: string
}
type Policy = {
  revision: number
  active: boolean
  legacy: boolean
  reviewed_at?: string
  reviewed_by?: string
  scopes: Scope[]
  rules: Rule[]
}
const kinds = { version: '默认范围', section: '章节', sheet: '工作表' }

export function ExportReview({ version, close }: { version: Row; close: () => void }) {
  const endpoint = '/versions/' + path(version.version_id)
  const policy = useLoad<Policy>(endpoint + '/export-policy')
  const [notice, setNotice] = useState('')
  return (
    <Dialog side title={'外发审核 · v' + version.version_no} close={close}>
      <h3>{version.filename}</h3>
      <small>仅用于 DeepSeek 合成问答。每次只发送与当前问题有关的获准片段。新版需重新审核。</small>
      <Load state={policy} />
      {notice && <Note>{notice}</Note>}
      {policy.data && (
        <Editor
          key={policy.data.revision}
          policy={policy.data}
          endpoint={endpoint}
          refresh={(message) => {
            setNotice(message)
            policy.reload()
          }}
          clear={() => setNotice('')}
        />
      )}
    </Dialog>
  )
}

function Editor({
  policy,
  endpoint,
  refresh,
  clear,
}: {
  policy: Policy
  endpoint: string
  refresh: (message: string) => void
  clear: () => void
}) {
  const [rules, update] = useState(policy.rules)
  const [page, setPage] = useState(0)
  const [preview, setPreview] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [revoking, setRevoking] = useState(false)
  const action = useAction()
  const original = useLoad(preview ? endpoint + '/preview' : null)
  const hasAllow = rules.some((r) => r.effect === 'allow')
  const dirty = JSON.stringify(policy.rules) !== JSON.stringify(rules)
  const size = 6
  const scopes = policy.scopes.slice(page * size, (page + 1) * size)
  function effect(id: string, model: string) {
    return rules.find((r) => r.model === model && r.scope_id === id)?.effect || ''
  }
  function change(scope_id: string, model: string, value: string) {
    const next = rules.filter((r) => r.scope_id !== scope_id || r.model !== model)
    if (value === 'allow' || value === 'deny') next.push({ scope_id, model, effect: value })
    update(next)
    setConfirmed(false)
    setRevoking(false)
    clear()
  }
  function save(revoke = false) {
    action.run(
      () =>
        write(endpoint + '/export-policy', {
          expected_revision: policy.revision,
          synthetic: !revoke && confirmed,
          rules: revoke ? [] : rules,
        }, 'PUT'),
      () => refresh(revoke ? '已撤回此版本的全部外发许可。' : '已保存此版本的审核决定。'),
    )
  }

  return (
    <div className="stack kfExport">
      <div className="kfExportSummary">
        <ShieldCheck />
        <div>
          <strong>{policy.revision ? '审核记录 #' + policy.revision : '未审核 · 仅本地'}</strong>
          {policy.reviewed_at && <small>{policy.reviewed_by} · {stamp(policy.reviewed_at)}</small>}
          <small>明确禁止优先。未设置时按版本规则执行，版本默认仅本地。章节只含本节直属片段。</small>
        </div>
      </div>
      {!policy.active && <Note warn>版本未生效或已失效。仅可查看或撤回既有许可。</Note>}
      {policy.legacy && <Note warn>历史版本未记录章节边界。可整版审核，或上传新版后分区审核。</Note>}
      {scopes.map((scope) => (
        <section className="kfScope" key={scope.id}>
          <div className="between">
            <small>{kinds[scope.kind]} · {scope.count} 个片段</small>
            <button
              className="ghost"
              aria-expanded={preview === scope.id}
              onClick={() => setPreview(preview === scope.id ? '' : scope.id)}
            >
              {preview === scope.id ? '收起原文' : '核对原文'}
            </button>
          </div>
          <h3>{scope.label}</h3>
          {scope.first_locator && <small>起始位置 · {scope.first_locator}</small>}
          {scope.blocked > 0 && <small className="blocked">{scope.blocked} 个待核或依赖公式的片段始终留在本地</small>}
          {preview === scope.id && (
            <div className="kfOriginal" tabIndex={0}>
              <Load state={original} />
              {original.data?.chunks
                .filter((c: Row) => scope.kind === 'version' || c.scope_id === scope.id)
                .map((c: Row) => (
                  <article key={c.chunk_id}>
                    <small>{c.locator}{c.requires_review ? ' · 待核' : ''}</small>
                    <p className="pre">{c.text}</p>
                  </article>
                ))}
            </div>
          )}
          {Object.entries(modelNames).map(([model, label]) => {
            const parent = effect('version', model)
            const local = effect(scope.id, model)
            const approved = policy.active && scope.count > scope.blocked &&
              parent !== 'deny' && local !== 'deny' && (local === 'allow' || parent === 'allow')
            return (
              <label key={model} className="kfModelRule">
                <span>
                  {label}
                  <small className={approved ? 'approved' : ''}>{approved ? '允许必要片段' : '仅本地'}</small>
                </span>
                <select
                  aria-label={scope.label + ' · ' + label}
                  value={local}
                  disabled={!policy.active || action.busy}
                  onChange={(event) => change(scope.id, model, event.target.value)}
                >
                  <option value="">{scope.kind === 'version' ? '默认仅本地' : '跟随版本'}</option>
                  <option value="allow" disabled={scope.count === scope.blocked || (scope.kind !== 'version' && parent === 'deny')}>允许外发</option>
                  <option value="deny">禁止外发</option>
                </select>
              </label>
            )
          })}
        </section>
      ))}
      <Pager count={policy.scopes.length} page={page} set={setPage} size={size} />
      {policy.active && hasAllow && dirty && !revoking && (
        <label className="kfCheck">
          <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          我已核对所有获准范围，确认仅含合成资料，允许所选模型用于问答。
        </label>
      )}
      <Alert error={action.error} />
      {action.error && (
        <button onClick={() => { action.clear(); refresh('') }}>重新载入审核记录</button>
      )}
      {revoking ? (
        <>
          <Note warn>即将撤回此版本两个模型的全部外发许可。已发送的请求不能撤回。</Note>
          <div className="actions">
            <button disabled={action.busy} onClick={() => setRevoking(false)}>取消</button>
            <button className="danger" disabled={action.busy} onClick={() => save(true)}>确认撤回</button>
          </div>
        </>
      ) : (
        <div className="actions">
          {policy.active && (
            <button className="primary" disabled={action.busy || !dirty || (hasAllow && !confirmed)} onClick={() => save()}>
              保存审核决定
            </button>
          )}
          {policy.rules.some((r) => r.effect === 'allow') && (
            <button disabled={action.busy} onClick={() => { clear(); setRevoking(true) }}>撤回全部许可</button>
          )}
        </div>
      )}
    </div>
  )
}
