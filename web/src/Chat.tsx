import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  ArrowUp,
  ArrowUpRight,
  BookOpen,
  BriefcaseBusiness,
  Check,
  ChevronRight,
  Clipboard,
  Cloud,
  Database,
  FilePenLine,
  FileStack,
  FileText,
  GitBranch,
  Library,
  MessageCircleMore,
  Plus,
  Square,
  ThumbsDown,
  ThumbsUp,
} from 'lucide-react'
import { path, useAction, useList, useLoad, useUser, write, type Row } from './api'
import { Alert, Badge, Dialog, Field, Load, Note, Title } from './ui'
import { cny, modelName, useGeneration } from './Generation'

const prompts = [
  {
    icon: BriefcaseBusiness,
    name: '差旅申请',
    text: '下周去上海出差，住宿上限是多少？需提前申请吗？帮我起草申请。',
  },
  { icon: BookOpen, name: '人事制度', text: '我还有多少年假？需要提前几个工作日申请？' },
  { icon: FileStack, name: '工单查询', text: 'VPN 客户端 3.0 登录超时，历史工单如何处理？' },
]
const states: Record<string, string> = {
  published: '审核通过',
  partial: '部分通过',
  sources_only: '仅展示来源',
  blocked: '已阻断',
  superseded: '已被新轮替代',
  cancelled: '已取消',
  failed: '运行失败',
}
const running = (state: string) => ['queued', 'running', 'reviewing'].includes(state)
const stage: Record<string, string> = {
  queued: '等待调度',
  running: '正在处理',
  reviewing: '审核结论',
  retrieval: '检索知识',
  business: '核对业务',
  review: '审核结论',
  generation: '生成概述',
}
function shortTitle(question: string) {
  const preset = prompts.find((p) => p.text === question)
  if (preset) return preset === prompts[0] ? '上海出差申请' : preset.name
  const first = question.split(/[？。！\n]/)[0] || question
  return first.length > 22 ? first.slice(0, 21) + '…' : first
}
const refreshed = () => window.dispatchEvent(new Event('session-change'))

function Citation({ id, close }: { id: string; close: () => void }) {
  const result = useLoad('/citations/' + path(id))
  const item = result.data
  return (
    <Dialog title="引用依据" close={close} side>
      <Load state={result} />
      {item && (
        <>
          <div>
            <Badge value="info">{item.kind === 'tool' ? '业务工具' : '原文片段'}</Badge>
            <h3>{item.title}</h3>
            <small>{item.locator}</small>
          </div>
          <blockquote>{item.text}</blockquote>
        </>
      )}
    </Dialog>
  )
}
function Report({ id, close }: { id: string; close: () => void }) {
  const result = useLoad('/reports/' + path(id))
  const item = result.data
  return (
    <Dialog title="统计报表" close={close} side>
      <Load state={result} />
      {item && (
        <>
          <p>统计日期 {item.as_of}</p>
          {item.start && (
            <small>
              {item.start} 至 {item.end}（不含结束日） · 共 {item.record_count} 笔
            </small>
          )}
          <div className="tableWrap">
            <table>
              <thead>
                <tr>
                  <th>分组</th>
                  <th>币种</th>
                  <th>金额</th>
                </tr>
              </thead>
              <tbody>
                {item.groups.map((row: Row, i: number) => (
                  <tr key={i}>
                    <td>{row.label}</td>
                    <td>{row.currency}</td>
                    <td>{row.amount}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Dialog>
  )
}
function Draft({ turn, close, reload }: { turn: Row; close: () => void; reload: () => void }) {
  const endpoint = '/drafts/' + path(turn.draft.draft_id)
  const result = useLoad(endpoint)
  const action = useAction()
  const draft = result.data
  function approvedField(key: string) {
    const field = draft?.fields[key]
    if (
      ['notice', 'limit'].includes(key) &&
      !turn.claims.some((claim: Row) => claim.claim_key === key && claim.text === field)
    )
      return '待核实'
    return field || '待补充'
  }
  const [purpose, edit] = useState<string>()
  const [source, showSource] = useState('')
  const editor = useRef<HTMLTextAreaElement>(null)
  const editVersion = useRef(0)
  const [acknowledged, acknowledge] = useState<Row>()
  const current = draft && acknowledged && acknowledged.draft_revision > draft.draft_revision
    ? acknowledged
    : draft
  const [confirm, ask] = useState(false)
  const [saved, setSaved] = useState(false)
  const dirty = purpose !== undefined && purpose !== (current?.fields.purpose || '')
  function leave() {
    if (!action.busy || action.error?.requestId) {
      if (dirty) ask(true)
      else close()
    }
  }
  useEffect(() => {
    if (!dirty) return
    function guard(e: BeforeUnloadEvent) {
      e.preventDefault()
      e.returnValue = true
    }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [dirty])
  function save(exit = false) {
    if (!current || !purpose?.trim()) return
    const sentVersion = editVersion.current
    action.run(
      () =>
        write(
          endpoint,
          {
            turn_id: turn.turn_id,
            expected_draft_revision: current.draft_revision,
            fields: { purpose: purpose.trim() },
          },
          'PATCH',
        ),
      (receipt) => {
        acknowledge(receipt)
        reload()
        result.reload()
        if (sentVersion !== editVersion.current) return
        setSaved(true)
        edit(undefined)
        if (exit) close()
      },
      (e) => {
        if (e.status === 409) result.reload()
      },
    )
  }
  return (
    <>
    <Dialog side title="差旅申请草稿" close={leave}>
      <Load state={result} />
      {draft && current && (
        <>
          <div className="between">
            <Badge value={dirty ? 'pending' : 'info'}>
              {dirty ? '未保存' : '修订 ' + current.draft_revision}
            </Badge>
            <small>仅保存草稿，不提交审批</small>
          </div>
          <div className="itinerary stack">
            <h2>
              <BriefcaseBusiness /> {draft.fields.city || '待确认目的地'}
            </h2>
            <dl>
              {[
                ['出发日期', 'departure_date'],
                ['住宿标准', 'limit'],
                ['申请时限', 'notice'],
              ].map(([title, key]) => (
                <div key={key}>
                  <dt>{title}</dt>
                  <dd>{approvedField(key)}</dd>
                </div>
              ))}
            </dl>
          </div>
          {!draft.fields.departure_date && (
            <small>出发日期尚未确定。可在问答区选择出发日，再次提问核对适用制度。</small>
          )}
          <Field name="出差事由">
            <textarea
              ref={editor}
              rows={5}
              maxLength={500}
              placeholder="请填写本次出差的工作安排"
              value={purpose ?? current.fields.purpose ?? ''}
              onChange={(e) => {
                editVersion.current++
                edit(e.target.value)
                setSaved(false)
              }}
            />
          </Field>
          <div className="actions">
            {turn.citations?.filter((item: Row) => item.kind === 'document').map((item: Row) => (
              <button className="ghost" key={item.citation_id} onClick={() => showSource(item.citation_id)}>
                查看原文 · {item.title}
              </button>
            ))}
          </div>
          {action.error?.status === 409 && (
            <Note warn>
              草稿已有新版。当前已保存的事由为“{draft.fields.purpose || '未填写'}”。核对后可再次保存。
            </Note>
          )}
          {saved && <Note>草稿已保存</Note>}
          <Alert error={action.error} />
          {confirm ? (
            <>
              <Note warn>草稿还有未保存的内容，要保存后再关闭吗？</Note>
              <div className="actions">
                <button onClick={() => ask(false)}>继续编辑</button>
                <button onClick={close}>放弃修改</button>
                <button
                  className="primary"
                  disabled={action.busy || !purpose?.trim()}
                  onClick={() => save(true)}
                >
                  保存并关闭
                </button>
              </div>
            </>
          ) : (
            <button
              className="primary"
              onClick={() => save()}
              disabled={action.busy || !dirty || !purpose?.trim()}
            >
              保存草稿
            </button>
          )}
        </>
      )}
    </Dialog>
    {source && (
      <Citation id={source} close={() => {
        showSource('')
        requestAnimationFrame(() => editor.current?.focus({ preventScroll: true }))
      }} />
    )}
    </>
  )
}
function FeedbackButtons({ id, text }: { id: string; text: string }) {
  const action = useAction()
  const [dialog, setDialog] = useState(false)
  const [comment, setComment] = useState('')
  const [message, setMessage] = useState('')
  function rate(rating: string) {
    action.run(
      () =>
        write('/messages/' + path(id) + '/feedback', {
          rating,
          correction: rating === 'correction' ? comment : undefined,
        }),
      () => {
        setDialog(false)
        setMessage('感谢反馈')
        setComment('')
      },
    )
  }
  return (
    <div className="feedback">
      <button
        className="icon"
        title="复制回答"
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(text)
            setMessage('已复制')
          } catch {
            setMessage('请手动选择文字复制')
          }
        }}
      >
        <Clipboard />
      </button>
      <button className="icon" title="有帮助" disabled={action.busy} onClick={() => rate('up')}>
        <ThumbsUp />
      </button>
      <button className="icon" title="没有帮助" disabled={action.busy} onClick={() => rate('down')}>
        <ThumbsDown />
      </button>
      <button className="ghost" onClick={() => setDialog(true)}>
        <MessageCircleMore />
        纠错
      </button>
      <small role="status">{message}</small>
      {!dialog && <Alert error={action.error} />}
      {dialog && (
        <Dialog title="提交纠错" close={() => setDialog(false)}>
          <Field name="请指出错误和正确依据">
            <textarea rows={4} maxLength={500} value={comment} onChange={(e) => setComment(e.target.value)} />
          </Field>
          <Alert error={action.error} />
          <button
            className="primary"
            disabled={action.busy || !comment.trim()}
            onClick={() => rate('correction')}
          >
            提交反馈
          </button>
        </Dialog>
      )}
    </div>
  )
}
function ClaimText({ claim }: { claim: Row }) {
  const text = String(claim.text || '')
  const match = text.match(/^(.*?)(\d+(?:\.\d+)?)(.*)$/s)
  return (
    <div className="claimText">
      {match && ['limit', 'notice'].includes(claim.claim_key) ? (
        <>
          {match[1]}
          <strong>{match[2]}</strong>
          {match[3]}
        </>
      ) : (
        text
      )}
    </div>
  )
}
function TraceRail({ id }: { id: string }) {
  const result = useLoad('/traces/' + path(id))
  if (result.loading) return <div className="traceRail" aria-hidden="true" />
  if (!result.data?.spans?.length) return null
  return (
    <div className="traceRail">
      {result.data.spans.map((span: Row) => (
        <span key={span.span_id} className={span.status === 'completed' ? 'checked' : ''}>
          {span.status === 'completed' && <Check />}
          {stage[span.stage] || span.stage}
          {span.status === 'skipped' ? '（跳过）' : ''}
        </span>
      ))}
    </div>
  )
}
function Answer({ message, reload, latest }: { message: Row; reload: () => void; latest: boolean }) {
  const user = useUser()
  const turn = message.result || message
  const [citation, showCitation] = useState('')
  const [panel, setPanel] = useState('')
  const visible =
    turn.visibility !== 'hidden' && ['published', 'sources_only', 'partial'].includes(turn.state)
  const claims: Row[] =
    visible && turn.state !== 'sources_only'
      ? [...(turn.claims || [])].sort(
          (a, b) => Number(b.claim_key === 'limit') - Number(a.claim_key === 'limit'),
        )
      : []
  const sources: Row[] = visible ? turn.citations || [] : []
  const details = claims.map((c) => c.text).join('\n')
  const text = turn.text || message.text || ''
  const generated =
    visible && turn.mode === 'deepseek' && turn.state !== 'sources_only' && claims.length
      ? turn.generated_text
      : null
  return (
    <article className="answer">
      <div className="row">
        <img src="/mark.svg" width={30} alt="" />
        <strong>KnowFlow</strong>
        <Badge value={turn.state === 'partial' || turn.state === 'sources_only' ? 'pending' : turn.state}>
          {states[turn.state]}
        </Badge>
        {visible && turn.mode === 'local_demo' && <small>本地演练</small>}
        {generated && (
          <small>
            {modelName(turn.model)} · {turn.usage?.tokens ?? '—'} Token · 估算上界 {cny(turn.usage?.cost)}
          </small>
        )}
        {turn.trace_id && user.permissions.includes('trace') && (
          <Link
            className="traceLink"
            state={{ from: location.pathname }}
            to={'/traces/' + path(turn.trace_id)}
          >
            <GitBranch />
            查看追踪
          </Link>
        )}
      </div>
      {latest &&
        turn.trace_id &&
        user.permissions.includes('trace') &&
        ['visible', 'full'].includes(turn.visibility) && <TraceRail id={turn.trace_id} />}
      {turn.visibility === 'hidden' ? (
        <Note warn>当前无权查看本轮内容。</Note>
      ) : (
        <>
          {generated && <p className="pre generatedOverview">{generated}</p>}
          {visible && turn.mode === 'deepseek' && !generated && (
            <small>本轮无可展示的 DeepSeek 概述，请以当前可见来源为准。</small>
          )}
          {text && text !== details && text !== turn.generated_text && <p className="pre">{text}</p>}
          {claims.length > 0 && (
            <div className="claims">
              {claims.map((c) => (
                <div className="claim" key={c.claim_id}>
                  <small>
                    {c.claim_key === 'notice'
                      ? '申请时限'
                      : c.claim_key === 'limit'
                        ? '住宿上限'
                        : '核对结果'}
                  </small>
                  <ClaimText claim={c} />
                  <div className="actions">
                    {(c.citation_ids || []).map((cid: string) => {
                      const index = sources.findIndex((x) => x.citation_id === cid)
                      return index < 0 ? null : (
                        <button
                          key={cid}
                          className="cite"
                          title={sources[index].title}
                          onClick={() => showCitation(cid)}
                        >
                          [{index + 1}]{' '}
                          {sources[index].kind === 'tool'
                            ? '业务回执'
                            : sources[index].locator || sources[index].title}
                          <ArrowUpRight />
                        </button>
                      )
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
          {!!sources.length && (
            <div className="sources">
              {sources.map((source, i) => (
                <button
                  className="ghost"
                  key={source.citation_id}
                  onClick={() => showCitation(source.citation_id)}
                >
                  {source.kind === 'tool' ? <Database /> : <FileText />}[{i + 1}] {source.title}
                </button>
              ))}
            </div>
          )}
          {visible && (
            <div className="actions">
              {turn.draft?.draft_id && (
                <button className="primary" onClick={() => setPanel('draft')}>
                  <FilePenLine />
                  查看申请草稿
                  <ChevronRight />
                </button>
              )}
              {turn.report?.report_id && (
                <button onClick={() => setPanel('report')}>
                  查看统计报表
                  <ChevronRight />
                </button>
              )}
              {turn.state !== 'sources_only' &&
                message.message_id &&
                user.permissions.includes('feedback') && (
                  <FeedbackButtons
                    id={message.message_id}
                    text={[...new Set([generated, text, details].filter(Boolean))].join('\n')}
                  />
                )}
            </div>
          )}
          {citation && <Citation id={citation} close={() => showCitation('')} />}
          {panel === 'draft' && <Draft turn={turn} reload={reload} close={() => setPanel('')} />}
          {panel === 'report' && <Report id={turn.report.report_id} close={() => setPanel('')} />}
        </>
      )}
    </article>
  )
}
function Progress({ id, done }: { id: string; done: () => void }) {
  const result = useLoad('/turns/' + path(id), (v) => running(v.state))
  const turn = result.data
  const action = useAction()
  useEffect(() => {
    if (turn && !running(turn.state)) done()
  }, [turn])
  return (
    <div className="stack" role="status">
      <Load state={result} />
      {turn && running(turn.state) && (
        <div className="between">
          <div className="row">
            <img width={28} src="/mark.svg" alt="KnowFlow" />
            {stage[turn.stage] || stage[turn.state]}…
          </div>
          <button
            disabled={action.busy}
            onClick={() =>
              action.run(
                () => write('/turns/' + path(id) + '/cancel', { expected_revision: turn.revision }),
                done,
                result.reload,
              )
            }
          >
            <Square />
            停止
          </button>
        </div>
      )}
      <Alert error={action.error} />
    </div>
  )
}
export default function Chat() {
  const { id } = useParams()
  const user = useUser()
  const navigate = useNavigate()
  const sessions = useList(id ? '/sessions' : null)
  const messages = useList(id ? '/sessions/' + path(id) + '/messages' : null)
  const bases = useList('/knowledge-bases')
  const generation = useGeneration()
  const [model, setModel] = useState('')
  const [fallback, allowFallback] = useState(false)
  const [planWithModel, setPlanWithModel] = useState(false)
  useEffect(() => {
    allowFallback(false)
    setPlanWithModel(false)
  }, [model])
  const [kb, choose] = useState('')
  const [text, setText] = useState('')
  const [date, setDate] = useState('')
  const [showDate, setShowDate] = useState(false)
  const [turnId, waitFor] = useState('')
  const action = useAction()
  const input = useRef<HTMLTextAreaElement>(null)
  const end = useRef<HTMLDivElement>(null)
  const items = messages.data?.items || []
  const latest = items.at(-1)
  const pending = turnId || (latest && running(latest.state) ? latest.turn_id : '')
  const current = sessions.data?.items.find((s) => s.session_id === id)
  const examples = user.role === 'restricted' ? prompts.slice(2) : prompts
  const canSelect = !!text.trim() && generation.available && !pending && !action.busy
  function changeText(value: string) {
    setText(value)
    setModel('')
  }
  const selectionHint = !generation.available
    ? generation.reason
    : '已审核的合成资料可使用 DeepSeek'
  useEffect(() => {
    if (items.length) end.current?.scrollIntoView({ block: 'nearest' })
  }, [items.length, pending])
  function send() {
    const question = text.trim()
    if (!question || action.busy || pending) return
    if (model && !(canSelect && generation.models.includes(model))) return
    action.run(
      async () => {
        const sid = id || (await write('/sessions', { title: shortTitle(question) })).session_id
        const turn = await write('/sessions/' + path(sid) + '/messages', {
          question,
          knowledge_base_ids: kb ? [kb] : undefined,
          trip_fields: date ? { departure_date: date } : undefined,
          generation_model: model || undefined,
          reviewed_only: !!model,
          allow_fallback: !!model && fallback,
          model_planning: !!model && planWithModel,
        })
        return { sid, turn }
      },
      ({ sid, turn }) => {
        setModel('')
        refreshed()
        if (!id) navigate('/chat/' + path(sid))
        else {
          setText('')
          waitFor(turn.turn_id)
          messages.reload()
        }
      },
      () => {
        setModel('')
        generation.reload()
      },
    )
  }
  const empty = !items.length && !messages.loading && !messages.error
  const suggestions = [
    ...(user.role === 'restricted' ? [] : [['只问申请时限', '出差需要提前多少个工作日提交申请？']]),
    ...(user.permissions.includes('report')
      ? [['查季度报表', '按城市和币种汇总我 2026 年第一季度的差旅支出。']]
      : []),
    ...(user.role === 'restricted' ? [['换个版本', 'VPN 客户端 2.1 登录超时，历史工单如何处理？']] : []),
  ]
  return (
    <div className="page chat">
      <Title
        section={1}
        title={current?.title ? shortTitle(current.title) : '问答工作台'}
        sub={model ? '本轮将使用 ' + modelName(model) : generation.available ? '默认本地演练 · ' + selectionHint : selectionHint}
      >
        {id && (
          <Link className="button" to="/chat">
            <Plus />
            新建会话
          </Link>
        )}
      </Title>
      <div className="conversation">
        <Load state={messages} />
        {empty && (
          <div className="welcome">
            <img src="/mark.svg" width={58} alt="KnowFlow" />
            <h2>你好，{user.name}</h2>
            <p>
              {user.role === 'restricted'
                ? '使用获准的知识库查询公开工单。'
                : '从制度原文找到依据，核对业务信息，整理申请草稿。'}
            </p>
            <div className="prompts">
              {examples.map((p) => (
                <button
                  key={p.name}
                  onClick={() => {
                    changeText(p.text)
                    input.current?.focus()
                  }}
                >
                  <div className="row">
                    <p.icon />
                    <strong>{p.name}</strong>
                    <ArrowUpRight />
                  </div>
                  <span>{p.text}</span>
                </button>
              ))}
            </div>
          </div>
        )}
        <div className="thread">
          {items.map((msg) =>
            msg.origin === 'user' ? (
              <div className="userMessage" key={msg.message_id}>
                <p>{msg.text}</p>
                <span className="avatar">{user.name.slice(0, 1)}</span>
              </div>
            ) : (
              <Answer message={msg} latest={msg === latest} key={msg.message_id} reload={messages.reload} />
            ),
          )}
          {latest?.origin === 'user' && !pending && states[latest.state] && (
            <Note warn>{states[latest.state]}</Note>
          )}
          {pending && (
            <Progress
              key={pending}
              id={pending}
              done={() => {
                waitFor('')
                messages.reload()
                generation.reload()
                refreshed()
              }}
            />
          )}
          <div ref={end} />
        </div>
      </div>
      <div className="composeArea">
        <Alert error={action.error} />
        <Alert error={bases.error} retry={bases.reload} />
        {!empty && !pending && !!items.length && (
          <div className="suggestions actions">
            {suggestions.map(([name, sample]) => (
              <button
                key={name}
                onClick={() => {
                  changeText(sample)
                  input.current?.focus()
                }}
              >
                {name}
              </button>
            ))}
          </div>
        )}
        <div className="composer">
          <textarea
            aria-label="输入问题"
            placeholder={empty ? '输入问题，或选择上方示例…' : '继续提问…'}
            rows={2}
            ref={input}
            maxLength={2000}
            value={text}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                send()
              }
            }}
            onChange={(e) => changeText(e.target.value)}
          />
          <div className="actions">
            <label className="scope">
              <Library />
              <select
                aria-label="知识范围"
                value={kb}
                onChange={(e) => {
                  choose(e.target.value)
                  setModel('')
                }}
              >
                <option value="">全部可用知识库</option>
                {bases.data?.items.map((b) => (
                  <option key={b.kb_id} value={b.kb_id}>
                    {b.name}
                  </option>
                ))}
              </select>
            </label>
            {user.role !== 'restricted' &&
              (showDate || date ? (
                <input
                  aria-label="出发日期"
                  type="date"
                  value={date}
                  onChange={(e) => {
                    setDate(e.target.value)
                    setModel('')
                  }}
                />
              ) : (
                <button className="ghost" onClick={() => setShowDate(true)}>
                  <Plus />
                  出发日期
                </button>
              ))}
            <label
              className={'scope generationSelect' + (model ? ' external' : '')}
              title={model ? '本轮发给 ' + modelName(model) : selectionHint}
            >
              <Cloud />
              <select
                aria-label="本轮生成方式"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                disabled={!canSelect}
              >
                <option value="">本地演练</option>
                {generation.models.map((key) => (
                  <option key={key} value={key}>
                    {modelName(key)}
                  </option>
                ))}
              </select>
            </label>
            <button
              className="primary send"
              aria-label={model ? '发送至 ' + modelName(model) : '发送'}
              onClick={send}
              disabled={!text.trim() || action.busy || !!pending || messages.loading || !!messages.error}
            >
              <ArrowUp />
            </button>
          </div>
          {model && (
            <div className="externalNotice" role="status">
              仅发送本轮提炼的任务、核准的合成事实和必要模拟值。预算余 {cny(generation.data?.remaining_cny)}。
              <label className="row consent">
                <input type="checkbox" checked={planWithModel} onChange={(e) => setPlanWithModel(e.target.checked)} />
                允许模型规划本轮步骤，最多增加一次计费调用。工具权限仍由本地核对。
              </label>
              <label className="row consent">
                <input type="checkbox" checked={fallback} onChange={(e) => allowFallback(e.target.checked)} />
                超时或限流时，允许切换一次至另一个已获授权的模型
              </label>
            </div>
          )}
        </div>
        <small>仅使用合成资料，重要信息请核对原文。Enter 发送，Shift + Enter 换行。</small>
      </div>
    </div>
  )
}
