import { useEffect, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  GitCompareArrows,
  Play,
  Plus,
  Search,
  Workflow,
  ShieldCheck,
  Server,
} from 'lucide-react'
import { ongoing, path, percent, stamp, useAction, useList, useLoad, write, type Row } from './api'
import { Alert, Badge, Dialog, Empty, Field, Load, Metrics, Note, Pager, Tabs, Title } from './ui'
import { cny, modelName, useGeneration } from './Generation'

const experiments: Record<string, string> = {
  retrieval: '检索策略',
  rerank: '重排序',
  agents: 'Agent 隔离对照',
  models: '生成模型',
  single: '混合检索与重排',
}
const variants: Record<string, string> = {
  keyword: '关键词',
  vector: '向量',
  hybrid: '混合',
  rerank: '重排',
  one_agent: '单 Agent',
  three_agents: '三 Agent',
  primary_model: '主模型',
  secondary_model: '对照模型',
}
const variantLabel = (run: Row) =>
  run.summary?.model ? modelName(run.summary.model) : variants[run.variant] || run.variant
const metrics: Record<string, string> = {
  recall_at_5: 'Recall@5',
  answer_accuracy: '回答正确率',
  citation_support: '引用支持率',
  tool_accuracy: '工具正确率',
  leakage: '越权泄漏',
  unreviewed_publication: '未审发布',
}
const verdict: Record<string, string> = { agree: '同意原判', disagree: '不同意原判', pending: '暂缓判断' }
const ratings: Record<string, string> = { up: '有帮助', down: '没有帮助', correction: '纠错' }
const decisions: Record<string, string> = {
  adopted: '采纳并入集',
  rejected: '驳回',
  needs_info: '要求补充',
}
const duration = (ms?: number) => (ms == null ? '—' : Number(ms.toFixed(2)) + ' ms')
const runPath = (id: string) => '/evaluations/runs/' + path(id)
const choices = (options: Record<string, string>) =>
  Object.entries(options).map(([key, title]) => (
    <option key={key} value={key}>
      {title}
    </option>
  ))
function EvaluationTabs() {
  return (
    <Tabs
      items={[
        ['/evaluations/compare', '实验对比'],
        ['/evaluations/datasets', '评测题集'],
        ['/feedback', '反馈与复测'],
      ]}
    />
  )
}
function Runs({ items, select }: { items: Row[]; select?: (row: Row) => void }) {
  const hasModels = items.some((row) => ['models', 'agents'].includes(row.experiment))
  return (
    <div className="tableWrap">
      <table>
        <thead>
          <tr>
            <th>实验与方案</th>
            <th>状态</th>
            <th>完成</th>
            <th>{hasModels ? '质量指标' : 'Recall@5'}</th>
            <th>P95 耗时</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          {items.map((row) => (
            <tr key={row.run_id}>
              <td>
                <strong>
                  {experiments[row.experiment] || row.experiment} · {variantLabel(row)}
                </strong>
                <small>
                  {row.dataset_name} · {stamp(row.created_at)}
                </small>
              </td>
              <td>
                <Badge value={row.status} />
                {row.reason && <small>{row.reason}</small>}
                {row.experiment === 'models' && row.summary?.planned != null && (
                  <small>
                    {row.summary?.token_usage ?? '—'} Token · 估算上界 {cny(row.summary?.cost)}
                  </small>
                )}
              </td>
              <td data-label="完成">
                {row.experiment === 'models' && row.summary?.planned != null
                  ? (row.summary.generated ?? '—') + ' / ' + row.summary.planned + ' 题生成'
                  : row.completed + ' / ' + row.case_count}
              </td>
              {row.experiment === 'agents' ? (
                <td data-label="质量指标">
                  初稿事实词 {row.summary?.draft_matches ?? '—'} / {row.summary?.answer_observed ?? '—'}
                  <small>工具意图 {row.summary?.intents_matched ?? '—'} / {row.summary?.replayed ?? '—'}</small>
                </td>
              ) : row.experiment === 'models' ? (
                <td data-label="质量指标">
                  事实词 {row.summary?.fact_matches ?? '—'} / {row.summary?.answer_observed ?? '—'}
                  <small>引用组 {row.summary?.citation_matches ?? '—'} / {row.summary?.planned ?? '—'}</small>
                </td>
              ) : (
                <td data-label="Recall@5">
                  {hasModels && 'Recall@5 '}{percent(row.summary?.metrics?.recall_at_5?.value)}
                </td>
              )}
              <td data-label="P95">{duration(row.summary?.p95_ms)}</td>
              <td>
                <div className="actions">
                  {select && row.comparison_id && (
                    <button className="ghost" onClick={() => select(row)}>
                      <GitCompareArrows />
                      对比
                    </button>
                  )}
                  <Link to={runPath(row.run_id)}>
                    结果
                    <ChevronRight />
                  </Link>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
function Paired({ comparison }: { comparison: Row }) {
  const { matched, expected, delta, improved, regressed, unchanged, mean_rerank_ms, reason } =
    comparison.paired
  const models = comparison.experiment === 'models'
  const agents = comparison.experiment === 'agents'
  return (
    <>
      <h3>
        {agents
          ? '三 Agent 相对单 Agent · 初稿事实词匹配率'
          : models
          ? 'V4 Pro 相对 Flash · 事实词完全匹配率'
          : (comparison.experiment === 'rerank' ? '重排相对混合检索' : '混合检索相对向量检索') +
            ' · Recall@5'}
      </h3>
      <Metrics
        items={[
          [models || agents ? '证据相同的配对题' : '配对样例', matched + ' / ' + expected],
          ['平均变化', delta == null ? '—' : (delta * 100).toFixed(1) + ' 个百分点'],
          ['改善 / 不变 / 下降', improved + ' / ' + unchanged + ' / ' + regressed],
          models || agents
            ? ['可比较事实词的题数', comparison.paired.answer_pairs ?? '—']
            : ['平均重排耗时', duration(mean_rerank_ms)],
        ]}
      />
      {models && <small>仅对两侧都有结果的可答题计算差值。事实词匹配仅作诊断，正式结论需要独立复核。</small>}
      {agents && <small>两侧共用前五条证据和模拟业务记录，只对比初稿。进入三 Agent 结果查看审核、修订和留空情况。</small>}
      {reason && reason !== comparison.reason && <Note warn>{reason}</Note>}
    </>
  )
}
export function Compare() {
  const datasets = useList('/datasets')
  const generation = useGeneration()
  const runs = useList('/evaluations/runs', (list) => list.items.some(ongoing))
  const [params, setParams] = useSearchParams()
  const comparisonId = params.get('id')
  const comparison = useLoad(comparisonId ? '/evaluations/comparisons/' + path(comparisonId) : null, (data) =>
    data.runs.some(ongoing),
  )
  const [experiment, choose] = useState('retrieval')
  const [caseCount, setCaseCount] = useState('3')
  const [consent, setConsent] = useState(false)
  const external = experiment === 'models'
  const modelReady = generation.available && generation.models.length === 2
  const validCount = Number.isInteger(Number(caseCount)) && Number(caseCount) >= 1 && Number(caseCount) <= 26
  const eligible = (datasets.data?.items || []).filter((d) =>
    external || experiment === 'agents' ? d.dataset_revision === 'kf-core-v1' : !!d.dataset_revision,
  )
  const [page, setPage] = useState(0)
  const action = useAction()
  const busy = comparison.data?.runs?.some(ongoing)
  useEffect(() => {
    if (comparison.data?.experiment === 'agents' && !busy) runs.reload()
    if (comparison.data?.experiment === 'models' && !busy) {
      generation.reload()
      runs.reload()
    }
  }, [comparisonId, busy, comparison.data?.experiment])
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const revision = new FormData(e.currentTarget).get('dataset_revision')
    if (external && (!consent || !modelReady || !validCount || revision !== 'kf-core-v1')) return
    setConsent(false)
    action.run(
      () =>
        write('/evaluations/runs', {
          dataset_revision: revision,
          experiment,
          ...(external ? { model_case_limit: Number(caseCount), confirm_external: true } : {}),
        }),
      (value) => {
        runs.reload()
        setPage(0)
        if (value.comparison_id) setParams({ id: value.comparison_id })
      },
    )
  }
  return (
    <div className="page stack">
      <Title section={3} title="实验对比" sub="固定题集版本，每次只对比一项配置" />
      <EvaluationTabs />
      <form className="panel stack" onSubmit={submit}>
        <h2>新建实验</h2>
        <Load state={datasets} />
        <div className="actions alignEnd">
          <Field name="题集快照">
            <select name="dataset_revision" required onChange={() => setConsent(false)}>
              {eligible.map((row) => (
                <option value={row.dataset_revision} key={row.dataset_id}>
                  {row.name} · v{row.revision_count} · {row.case_count} 题
                </option>
              ))}
            </select>
          </Field>
          <Field name="对照变量">
            <select
              value={experiment}
              onChange={(e) => {
                choose(e.target.value)
                setConsent(false)
                if (e.target.value === 'models') generation.reload()
              }}
            >
              {choices(experiments)}
            </select>
          </Field>
          {external && (
            <Field name="对照题数">
              <input
                type="number"
                className="caseCount"
                required
                min={1}
                max={26}
                step={1}
                value={caseCount}
                onChange={(e) => {
                  setCaseCount(e.target.value)
                  setConsent(false)
                }}
              />
            </Field>
          )}
          {!external && (
            <button className="primary" disabled={action.busy || !eligible?.length}>
              <Play />
              启动实验
            </button>
          )}
        </div>
        {external ? (
          <div className="modelReview stack">
            <div className="between">
              <h3>DeepSeek Flash 与 V4 Pro 对照</h3>
              <span>剩余预算 {cny(generation.data?.remaining_cny)}</span>
            </div>
            <p>
              仅使用合成题集中的 26 道非工具文档题，按固定顺序抽取。两侧使用相同问题和证据。
              {validCount && <>本次最多调用 {2 * Number(caseCount)} 次，按用量计费。</>}
            </p>
            {!modelReady ? (
              <Note warn>{generation.available ? '需同时启用两种模型。' : generation.reason}</Note>
            ) : !eligible?.length && !datasets.loading ? (
              <Note warn>缺少获准的合成题集 kf-core-v1。</Note>
            ) : !validCount ? (
              <Note warn>请输入 1 至 26 的整数。</Note>
            ) : null}
            <div className="between">
              <label className="row consent">
                <input
                  type="checkbox"
                  checked={consent}
                  disabled={!modelReady || !eligible?.length || !validCount || action.busy}
                  onChange={(e) => setConsent(e.target.checked)}
                />
                允许本次向 DeepSeek 发送选中的合成问题和必要证据
              </label>
              <button
                className="primary"
                disabled={!consent || !modelReady || !eligible?.length || !validCount || action.busy}
              >
                <Play /> 启动模型对照
              </button>
            </div>
          </div>
        ) : (
          <small>
            {experiment === 'agents'
              ? '仅用内置诊断题，本地抽取初稿并模拟工具回执。不会发送给模型、执行真实工具或发布到会话。'
              : '本地检索实验只统计实际运行的指标。缺少验证结果的指标显示为 —。'}
          </small>
        )}
        <Alert error={action.error} />
      </form>
      <Load state={comparison} />
      {comparison.data && (
        <section className="panel stack">
          <div className="between">
            <h2>同组对比</h2>
            <button className="ghost" onClick={() => setParams({})}>
              收起
            </button>
          </div>
          <Runs items={comparison.data.runs} />
          {comparison.data.paired && <Paired comparison={comparison.data} />}
          {comparison.data.reason && <Note warn>{comparison.data.reason}</Note>}
        </section>
      )}
      <section className="panel stack">
        <h2>运行记录</h2>
        <Load state={runs} />
        {runs.data &&
          (runs.data.items.length ? (
            <>
              <Runs
                items={runs.data.items.slice(page * 10, page * 10 + 10)}
                select={(r) => setParams({ id: r.comparison_id })}
              />
              <Pager count={runs.data.items.length} page={page} set={setPage} />
            </>
          ) : (
            <Empty>尚未运行实验</Empty>
          ))}
      </section>
    </div>
  )
}
export function Datasets() {
  const sets = useList('/datasets')
  const [id, select] = useState('')
  const [revision, choose] = useState('')
  const [page, setPage] = useState(0)
  const [mode, show] = useState('')
  const [cases, edit] = useState([{ question: '', evidence: '' }])
  const action = useAction()
  const active = sets.data?.items.find((s) => s.dataset_id === id) || sets.data?.items[0]
  const endpoint = active ? '/datasets/' + path(active.dataset_id) + '/versions' : null
  const versions = useList(endpoint)
  const snapshot =
    versions.data?.items.find((v) => v.dataset_revision === revision) || versions.data?.items[0]
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const data = Object.fromEntries(new FormData(e.currentTarget))
    const create = mode === 'new'
    action.run(
      () => write(create ? '/datasets' : endpoint!, create ? data : { cases }),
      (value) => {
        show('')
        sets.reload()
        setPage(0)
        edit([{ question: '', evidence: '' }])
        if (create) select(value.dataset_id)
        else versions.reload()
        choose(value.dataset_revision || '')
      },
    )
  }
  return (
    <div className="page stack">
      <Title section={3} title="评测题集" sub="版本冻结后只读，每次运行记录所用快照">
        <button className="primary" onClick={() => show('new')}>
          <Plus />
          新建题集
        </button>
      </Title>
      <EvaluationTabs />
      <Load state={sets} />
      {active && (
        <section className="panel stack">
          <div className="between">
            <div className="actions">
              <select
                aria-label="选择题集"
                value={active.dataset_id}
                onChange={(e) => {
                  select(e.target.value)
                  choose('')
                  setPage(0)
                }}
              >
                {sets.data?.items.map((s) => (
                  <option key={s.dataset_id} value={s.dataset_id}>
                    {s.name}
                  </option>
                ))}
              </select>
              {snapshot && (
                <select
                  aria-label="题集版本"
                  value={snapshot.dataset_revision}
                  onChange={(e) => {
                    choose(e.target.value)
                    setPage(0)
                  }}
                >
                  {versions.data?.items.map((v) => (
                    <option key={v.dataset_revision} value={v.dataset_revision}>
                      v{v.version} · {v.case_count} 题
                    </option>
                  ))}
                </select>
              )}
            </div>
            {['development', 'regression'].includes(active.purpose) && (
              <button onClick={() => show('version')}>
                <Plus />
                冻结新版本
              </button>
            )}
          </div>
          <Load state={versions} />
          {snapshot ? (
            <>
              <small>冻结时间 {stamp(snapshot.frozen_at)}</small>
              <div className="tableWrap">
                <table>
                  <thead>
                    <tr>
                      <th>领域</th>
                      <th>评测问题</th>
                      <th>主要格式</th>
                    </tr>
                  </thead>
                  <tbody>
                    {snapshot.cases.slice(page * 10, page * 10 + 10).map((r: Row) => (
                      <tr key={r.case_id}>
                        <td>{r.domain}</td>
                        <td className="wrap">{r.question}</td>
                        <td>{r.primary_format || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <Pager count={snapshot.cases.length} page={page} set={setPage} />
            </>
          ) : (
            !versions.loading && <Empty>题集暂无冻结版本</Empty>
          )}
        </section>
      )}
      {mode && (
        <Dialog title={mode === 'new' ? '新建题集' : '冻结新版本'} close={() => show('')}>
          <form className="stack" onSubmit={submit}>
            {mode === 'new' ? (
              <>
                <Field name="题集名称">
                  <input required name="name" maxLength={80} />
                </Field>
                <Field name="用途">
                  <select name="purpose">
                    <option value="development">开发验证</option>
                    <option value="regression">回归验证</option>
                  </select>
                </Field>
              </>
            ) : (
              <>
                <small>以下为完整新快照，原版本将保留。请只填入合成问题和对应的原文短语。</small>
                {cases.map((item, i) => (
                  <section className="panel stack" key={i}>
                    <Field name={'第 ' + (i + 1) + ' 题'}>
                      <input
                        required
                        minLength={3}
                        maxLength={300}
                        value={item.question}
                        onChange={(e) =>
                          edit(cases.map((c, j) => (i === j ? { ...c, question: e.target.value } : c)))
                        }
                      />
                    </Field>
                    <Field name="标准证据">
                      <input
                        required
                        minLength={2}
                        maxLength={180}
                        value={item.evidence}
                        onChange={(e) =>
                          edit(cases.map((c, j) => (i === j ? { ...c, evidence: e.target.value } : c)))
                        }
                      />
                    </Field>
                    {cases.length > 1 && (
                      <button type="button" onClick={() => edit(cases.filter((_, j) => j !== i))}>
                        移除此题
                      </button>
                    )}
                  </section>
                ))}
                <button type="button" onClick={() => edit([...cases, { question: '', evidence: '' }])}>
                  <Plus />
                  添加问题
                </button>
              </>
            )}
            <Alert error={action.error} />
            <button disabled={action.busy} className="primary">
              {mode === 'new' ? '创建题集' : '确认冻结'}
            </button>
          </form>
        </Dialog>
      )}
    </div>
  )
}
export function Results() {
  const { id } = useParams()
  const endpoint = runPath(id!)
  const result = useLoad(endpoint, ongoing)
  const run = result.data
  const rows = useList(run && !ongoing(run) ? endpoint + '/cases' : null)
  const [status, filter] = useState('')
  const [page, setPage] = useState(0)
  const summary = run?.summary
  const filtered = rows.data?.items.filter((r) => !status || r.status === status)
  return (
    <div className="page stack">
      <Link to={'/evaluations/compare' + (run?.comparison_id ? '?id=' + path(run.comparison_id) : '')}>
        <ArrowLeft />
        实验对比
      </Link>
      <Load state={result} />
      {run && (
        <>
          <Title section={3} title="运行结果" sub={run.dataset_name + ' · ' + variantLabel(run)}>
            <Badge value={run.status} />
          </Title>
          {run.reason && <Note warn>{run.reason}</Note>}
          <Metrics
            items={
              run.experiment === 'agents' && summary?.replayed != null
                ? [
                    ['已回放 / 题数', summary.replayed + ' / ' + run.case_count],
                    ['工具意图匹配', summary.intents_matched + ' / ' + summary.replayed],
                    ['初稿事实词匹配', summary.draft_matches + ' / ' + summary.answer_observed],
                    ['回放 P95 耗时', duration(summary.p95_ms)],
                  ]
                : run.experiment === 'models' && summary?.planned != null
                ? [
                    ['生成成功 / 计划题数', (summary.generated ?? '—') + ' / ' + summary.planned],
                    [
                      '事实词匹配 / 可答已测',
                      (summary.fact_matches ?? '—') + ' / ' + (summary.answer_observed ?? '—'),
                    ],
                    ['引用完整题数', summary.citation_matches],
                    ['生成 P95 耗时', duration(summary.p95_ms)],
                  ]
                : [
                    ['已完成', run.completed + ' / ' + run.case_count],
                    ['Recall@5', percent(summary?.metrics?.recall_at_5?.value)],
                    ['MRR@5', summary?.mrr_at_5?.toFixed(3)],
                    ['P95 耗时', duration(summary?.p95_ms)],
                  ]
            }
          />
          <div className="grid2">
            <section className="panel stack">
              <h2>质量指标</h2>
              {run.experiment === 'agents' && summary?.replayed != null && (
                <small>
                  本地回放仅检查工具意图与事实短语，不验证真实调用或回答正确率。
                  {run.variant === 'three_agents' &&
                    '审核后短语匹配 ' + summary.candidate_matches + ' / ' + summary.answer_observed +
                    '，退回修订 ' + summary.revisions + ' 次，整题拦截 ' + (summary.reviews?.withheld ?? 0) + ' 次。'}
                </small>
              )}
              {run.experiment === 'models' && (
                <small>自动匹配用于诊断。未选择、生成失败或缺少人工复核的指标保留未验证状态。</small>
              )}
              {Object.entries(metrics).map(([key, name]) => {
                const m = summary?.metrics?.[key]
                const count = ['leakage', 'unreviewed_publication'].includes(key)
                return (
                  <div key={key}>
                    <div className="between">
                      <span>{name}</span>
                      <div className="row">
                        <strong>{count ? (m?.value ?? '—') : percent(m?.value)}</strong>
                        <Badge value={m?.status || 'unverified'} />
                      </div>
                    </div>
                    {!count && m?.value != null && (
                      <div className="metricBar" aria-hidden="true">
                        <span style={{ width: percent(m.value) }} />
                        <i style={{ left: percent(m.target) }} />
                      </div>
                    )}
                    {m && (
                      <small>
                        目标 {count ? m.target + ' 次' : percent(m.target)} ·{' '}
                        {count ? '已观测 ' + m.observed : '分母 ' + m.denominator} · 缺证 {m.missing}
                      </small>
                    )}
                  </div>
                )
              })}
            </section>
            <section className="panel stack">
              <h2>运行信息</h2>
              <dl className="facts">
                {[
                  ['开始时间', stamp(run.created_at)],
                  ['实验', experiments[run.experiment] || run.experiment],
                  ['向量表示', run.config_snapshot?.embedding_profile],
                  ['重排序', run.config_snapshot?.reranker_profile],
                  ['生成模型', modelName(summary?.model || run.model)],
                  ['Token', summary?.token_usage ?? run.tokens],
                  ['费用估算上界', cny(summary?.cost ?? run.cost)],
                ].map(([title, value]) => (
                  <div key={title}>
                    <dt>{title}</dt>
                    <dd>{value ?? '—'}</dd>
                  </div>
                ))}
              </dl>
              <small>— 表示无计量或缺少可比数据，不按零计。指标线标记目标值。</small>
              {summary?.retrieval_measured != null && (
                <>
                  <h3>证据覆盖</h3>
                  <p>
                    已测 {summary.retrieval_measured} 题，前五集齐全部证据组的有 {summary.complete_groups}{' '}
                    题。{run.experiment === 'models' ? '生成' : run.experiment === 'agents' ? '检索与本地回放' : '检索'}耗时统计覆盖 {summary.timed} 题。
                  </p>
                </>
              )}
            </section>
          </div>
          <section className="panel stack">
            <div className="between">
              <h2>样例复核</h2>
              <select
                value={status}
                aria-label="样例状态"
                onChange={(e) => {
                  filter(e.target.value)
                  setPage(0)
                }}
              >
                <option value="">全部状态</option>
                <option value="failed">失败</option>
                <option value="passed">通过</option>
                <option value="unverified">未验证</option>
              </select>
            </div>
            <Load state={rows} />
            {ongoing(run) && <progress value={run.completed} max={run.case_count} />}
            {filtered && !filtered.length && <Empty>没有匹配样例</Empty>}
            {!!filtered?.length && (
              <>
                <div className="tableWrap">
                  <table>
                    <thead>
                      <tr>
                        <th>问题</th>
                        <th>原判</th>
                        <th>Recall@5</th>
                        <th>耗时</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filtered.slice(page * 10, page * 10 + 10).map((row) => (
                        <tr key={row.case_id}>
                          <td className="wrap">
                            {row.question}
                            <small>{row.reason || row.domain}</small>
                          </td>
                          <td>
                            <Badge value={row.status} />
                          </td>
                          <td data-label="Recall@5">{percent(row.recall_at_5)}</td>
                          <td data-label="耗时">{duration(row.elapsed_ms)}</td>
                          <td>
                            <Link to={endpoint + '/cases/' + path(row.case_id)}>
                              复核
                              <ChevronRight />
                            </Link>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <Pager page={page} count={filtered.length} set={setPage} />
              </>
            )}
          </section>
        </>
      )}
    </div>
  )
}
export function Review() {
  const { id, caseId } = useParams()
  const endpoint = runPath(id!) + '/cases/' + path(caseId)
  const result = useLoad(endpoint)
  const row = result.data
  const action = useAction()
  const [reason, setReason] = useState('')
  const [decision, setDecision] = useState('pending')
  const [confirm, setConfirm] = useState(false)
  const [saved, setSaved] = useState(false)
  const [version, setVersion] = useState<number>()
  useEffect(() => {
    if (row) setVersion(row.review_revision)
  }, [row])
  function save() {
    action.run(
      () => write(endpoint + '/reviews', { expected_review_revision: version, reason, verdict: decision }),
      () => {
        result.reload()
        setReason('')
        setSaved(true)
        setConfirm(false)
      },
      (e) => {
        if (e.status === 409) {
          setConfirm(true)
          setVersion(undefined)
          result.reload()
        }
      },
    )
  }
  return (
    <div className="page stack">
      <Link to={runPath(id!)}>
        <ArrowLeft />
        返回运行结果
      </Link>
      <Load state={result} />
      {row && (
        <>
          <Title section={3} title="单题复核" sub={row.domain}>
            <Badge value={row.status} />
          </Title>
          <section className="panel stack">
            <h2>{row.question}</h2>
            {row.reason && <small>{row.reason}</small>}
            {row.selected === false && <small>本题未纳入本次模型对照。</small>}
            <h3>标准证据</h3>
            {row.expected_evidence?.map((v: string, i: number) => (
              <blockquote key={i}>{v}</blockquote>
            ))}
          </section>
          {row.agent && (
            <section className="panel stack">
              <h2>{row.agent.review ? '三 Agent' : '单 Agent'} · 隔离候选</h2>
              <small>本地抽取与模拟工具回放，未写入员工会话。未标注的事实词不参与计分。</small>
              <h3>初稿 · {row.agent.draft_refs?.join('、') || row.agent.draft_ref || '无引用'}</h3>
              <blockquote className="pre">{row.agent.draft || '无初稿内容'}</blockquote>
              <Metrics items={[
                ['工具决策', ({ call: '调用', skip: '跳过', reject: '拒绝' } as Row)[row.agent.action]],
                ['意图与参数', row.intent_match ? '匹配' : '偏差'],
                ['初稿事实词', row.draft_match == null ? '不计分' : row.draft_match ? '匹配' : '缺失'],
                ['检索 / 回放', duration(row.retrieval_ms) + ' / ' + duration(row.agent_ms)],
              ]} />
              {row.agent.proposed_calls.map((call: Row, i: number) => (
                <small key={i}>{call.name} · 本人 · {JSON.stringify(call.arguments)}</small>
              ))}
              {row.agent.tool_references?.map((ref: Row) => (
                <small key={ref.id}>{ref.id} · {ref.text}</small>
              ))}
              {row.agent.review && (
                <>
                  <h3>审核后 · {row.agent.refs?.join('、') || row.agent.ref || '无引用'}</h3>
                  <p className="pre">{row.agent.candidate || '未保留候选内容'}</p>
                  <small>
                    {({ accepted: '保留初稿', filtered: '过滤后保留', withheld: '未通过' } as Row)[row.agent.review]}
                    {' · 修订 ' + row.agent.revisions + ' 次 '}
                    {row.agent.issues.map((issue: string) => ({
                      version: '版本不符', grade: '等级不符', conflict: '条款冲突待核', source: '证据无效', tool: '回执不符',
                    } as Row)[issue]).join('、')}
                  </small>
                </>
              )}
            </section>
          )}
          {row.generation && (
            <section className="panel stack">
              <div className="between">
                <h2>{modelName(row.generation.model)} · 生成记录</h2>
                <Badge value={row.generation.status} />
              </div>
              {row.generation.generated_text && <p className="pre">{row.generation.generated_text}</p>}
              <div className="actions">
                <Badge value={row.fact_match == null ? 'unverified' : row.fact_match ? 'passed' : 'failed'}>
                  事实词{row.fact_match == null ? '未验证' : row.fact_match ? '匹配' : '不匹配'}
                </Badge>
                <Badge
                  value={row.citation_match == null ? 'unverified' : row.citation_match ? 'passed' : 'failed'}
                >
                  引用{row.citation_match == null ? '未验证' : row.citation_match ? '完整' : '待核对'}
                </Badge>
                <small>引用编号 {row.generation.citation_ids?.join('、') || '—'}</small>
              </div>
              <Metrics
                items={[
                  ['输入 Token', row.generation.prompt_tokens],
                  ['输出 Token', row.generation.completion_tokens],
                  ['费用估算上界', cny(row.generation.cost_cny)],
                  ['生成耗时', duration(row.generation.duration_ms)],
                ]}
              />
              {row.evidence_digest && <small>证据摘要值 {row.evidence_digest}</small>}
            </section>
          )}
          <div className="grid2 alignStart">
            <section className="panel stack">
              <h2>实际召回 · 前五</h2>
              {!row.hits?.length && <Empty>无可见召回片段</Empty>}
              {row.hits?.slice(0, 5).map((hit: Row, i: number) => (
                <article key={hit.chunk_id || i}>
                  <strong>
                    {hit.evidence_id || i + 1}. {hit.title || hit.locator || '证据不可见'}
                  </strong>
                  {hit.title && <small>{hit.locator}</small>}
                  <blockquote>{hit.text}</blockquote>
                </article>
              ))}
            </section>
            <section className="panel stack">
              <h2>复核意见</h2>
              <small>新意见会追加到记录中，原判保持不变。</small>
              {row.reviews?.map((review: Row, i: number) => (
                <article key={i}>
                  <strong>{verdict[review.verdict]}</strong>
                  <small>{stamp(review.created_at)}</small>
                  <p>{review.reason}</p>
                </article>
              ))}
              <Field name="结论">
                <select value={decision} onChange={(e) => setDecision(e.target.value)}>
                  {choices(verdict)}
                </select>
              </Field>
              <Field name="判定依据">
                <textarea
                  rows={4}
                  maxLength={500}
                  value={reason}
                  onChange={(e) => {
                    setReason(e.target.value)
                    setSaved(false)
                  }}
                />
              </Field>
              {confirm && <Note warn>已获取其他人的新意见。请核对后重新确认。</Note>}
              {saved && <Note>复核意见已追加</Note>}
              <Alert error={action.error} />
              <button
                className="primary"
                disabled={action.busy || version === undefined || !reason.trim()}
                onClick={save}
              >
                {confirm ? '确认并追加意见' : '追加复核意见'}
              </button>
            </section>
          </div>
        </>
      )}
    </div>
  )
}
const traceStages: Record<string, string> = {
  retrieval: '检索 Agent',
  business: '业务执行 Agent',
  review: '结果审核 Agent',
  dispatch: '统一调度',
  publish: '结果发布',
  generation: '模型调用',
}
const laneIcons: Record<string, typeof Search> = {
  retrieval: Search,
  business: Workflow,
  review: ShieldCheck,
}
function TraceGraph({ spans }: { spans: Row[] }) {
  const [step, setStep] = useState(0)
  const [playing, play] = useState(false)
  const lanes = Array.from(new Set(spans.map((s) => s.stage)))
  const lane = (s: Row) => lanes.indexOf(s.stage)
  const chosen = spans[step]
  useEffect(() => {
    if (!playing) return
    const timer = window.setTimeout(() => {
      if (step + 1 === spans.length) play(false)
      else setStep(step + 1)
    }, 1200)
    return () => window.clearTimeout(timer)
  }, [playing, step, spans.length])
  function move(n: number) {
    play(false)
    setStep(n)
  }
  if (!chosen) return <Empty>暂无可见阶段</Empty>
  return (
    <div className="panel stack">
      <div className="between">
        <h2>多 Agent 协作</h2>
        <div className="actions">
          <button className="icon" title="上一步" disabled={!step} onClick={() => move(step - 1)}>
            <ChevronLeft />
          </button>
          <button
            className="ghost"
            onClick={() => {
              if (!playing) setStep(0)
              play(!playing)
            }}
          >
            <Play />
            {playing ? '停止回放' : '回放流程'}
          </button>
          <button
            className="icon"
            title="下一步"
            disabled={step === spans.length - 1}
            onClick={() => move(step + 1)}
          >
            <ChevronRight />
          </button>
        </div>
      </div>
      <div className="laneMap">
        <div className="laneHeaders">
          {lanes.map((stage) => {
            const Icon = laneIcons[stage] || Server
            return (
              <strong key={stage}>
                <Icon />
                {traceStages[stage] || stage}
              </strong>
            )
          })}
        </div>
        <div
          className="laneBody"
          style={{
            gridTemplateColumns: 'repeat(' + spans.length + ',1fr)',
            gridTemplateRows: 'repeat(' + lanes.length + ',80px)',
          }}
        >
          <svg
            className="edges"
            preserveAspectRatio="none"
            viewBox={'0 0 ' + spans.length * 100 + ' ' + lanes.length * 80}
            aria-hidden="true"
          >
            {spans.slice(1).map((s, i) => {
              const y = lane(spans[i]) * 80 + 40
              const y2 = lane(s) * 80 + 40
              return (
                <path
                  key={i}
                  d={
                    'M ' +
                    (50 + 100 * i) +
                    ' ' +
                    y +
                    ' H ' +
                    (100 + 100 * i) +
                    ' V ' +
                    y2 +
                    ' H ' +
                    (150 + 100 * i)
                  }
                  fill="none"
                  vectorEffect="non-scaling-stroke"
                  stroke={step > i ? '#445bcc' : '#a5b1cc'}
                />
              )
            })}
          </svg>
          {spans.map((s, i) => (
            <button
              key={s.span_id}
              aria-pressed={step === i}
              onClick={() => move(i)}
              className={'laneNode ' + s.stage}
              style={{ gridColumn: i + 1, gridRow: lane(s) + 1 }}
            >
              <span>{i + 1}</span>
              <strong>{traceStages[s.stage] || s.stage}</strong>
              <small>{duration(s.duration_ms)}</small>
            </button>
          ))}
        </div>
      </div>
      <div className="stack" aria-live="polite">
        <div className="between">
          <h3>
            第 {step + 1} 步 · {traceStages[chosen.stage] || chosen.stage}
          </h3>
          <div className="actions">
            <small>{duration(chosen.duration_ms)}</small>
            <Badge value={chosen.status} />
          </div>
        </div>
        <p>{typeof chosen.detail === 'string' ? chosen.detail : ''}</p>
      </div>
      <small>按真实执行顺序回放，节点间距不代表耗时。仅展示当前可见的阶段和计量。</small>
    </div>
  )
}
const planFields: Record<string, string> = {
  limit: '住宿限额', notice: '差旅申请时限', grade: '本人等级', grade_rule: '等级适用条款', report: '差旅汇总',
  policy: '年假制度', balance: '年假余额', ticket: '历史工单', excerpt: '资料查阅',
}
const planActions: Record<string, string> = {
  grade: '核对本人等级', read: '查阅有效原文', leave: '查询本人余额', report: '按期间汇总',
  deny: '拒绝查询', clarify: '补充条件',
}

function Decision({ entry }: { entry: Row }) {
  const decision = entry.decision
  return (
    <section className="panel stack">
      <div className="between">
        <h2>任务拆解 · 第 {entry.revision} 轮</h2>
        <span className="scope">{decision.mode === 'model' ? '模型建议已核验' : '本地规划'}</span>
      </div>
      {decision.repair && <small>仅修订{decision.repair.map((k: string) => planFields[k]).join('、')}。其他字段重新核验，未再次调用工具。</small>}
      {decision.reason && <small>{decision.reason === 'local_only'
        ? '该任务仅在本地处理。'
        : '模型规划不可用或未通过检查，已按本地规则继续。'}</small>}
      {decision.steps.map((step: Row, i: number) => (
        <div className="between listRow" key={step.goal}>
          <strong>{i + 1} · {planFields[step.goal]}</strong>
          <span>{planActions[step.action]}</span>
        </div>
      ))}
      <small>以上为拟执行步骤，实际执行与审核结果见协作记录。</small>
    </section>
  )
}

export function Trace() {
  const { id } = useParams()
  const from = useLocation().state?.from
  const result = useLoad('/traces/' + path(id))
  const trace = result.data
  return (
    <div className="page stack">
      <Link to={typeof from === 'string' && from.startsWith('/chat/') ? from : '/chat'}>
        <ArrowLeft />
        返回问答
      </Link>
      <Load state={result} />
      {trace && (
        <>
          <Title section={1} title="请求追踪" sub={trace.trace_id}>
            <Badge value={trace.status} />
          </Title>
          <Metrics
            items={[
              ['总耗时', duration(trace.duration_ms)],
              ['处理阶段', trace.spans.length],
              ['Token', trace.usage?.tokens],
              ['费用估算上界', cny(trace.usage?.cost)],
            ]}
          />
          {trace.plans?.map((entry: Row) => <Decision key={entry.revision} entry={entry} />)}
          <TraceGraph spans={trace.spans} />
          {!!trace.prompts?.length && (
            <section className="panel stack">
              <h2>本轮提示词快照</h2>
              <div className="actions">
                {trace.prompts.map((item: Row) => (
                  <span className="scope" key={item.role}>{item.name} · v{item.version}</span>
                ))}
              </div>
              <small>快照记录本轮配置。实际是否外发及调用的模型见调用明细。</small>
            </section>
          )}
          {!!trace.usage?.attempts?.length && (
            <section className="panel stack">
              <h2>模型调用明细</h2>
              {trace.usage.attempts.map((a: Row, i: number) => (
                <div key={i} className="between listRow">
                  <div>
                    <strong>
                      第 {i + 1} 次 · {modelName(a.model)} · {a.prompt_version === 'flow-plan-v1' ? '任务规划' : '整理回答'}
                    </strong>
                    <small>
                      输入 {a.prompt_tokens ?? '—'} Token · 输出 {a.completion_tokens ?? '—'} Token
                    </small>
                  </div>
                  <div className="actions">
                    <span>估算上界 {cny(a.cost_cny)}</span>
                    <small>{duration(a.duration_ms)}</small>
                    <Badge value={a.status} />
                  </div>
                </div>
              ))}
              <small>— 表示用量或费用尚未核实。未决请求保留预算占用，实际费用以服务商账单为准。</small>
            </section>
          )}
        </>
      )}
    </div>
  )
}
export function Feedback() {
  const entries = useList('/feedback')
  const [status, filter] = useState('')
  const [row, select] = useState<Row>()
  const [decision, setDecision] = useState('needs_info')
  const [page, setPage] = useState(0)
  const action = useAction()
  const navigate = useNavigate()
  const filtered = entries.data?.items.filter((r) => !status || r.status === status)
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const input = Object.fromEntries(new FormData(e.currentTarget))
    action.run(
      () => write('/feedback/' + path(row?.feedback_id) + '/review', { decision, ...input }),
      () => {
        entries.reload()
        select(undefined)
        setPage(0)
      },
    )
  }
  return (
    <div className="page stack">
      <Title section={3} title="反馈与复测" sub="将有依据的反馈整理为合成问题，单独发起复测" />
      <EvaluationTabs />
      <section className="panel stack">
        <div className="between">
          <h2>用户反馈</h2>
          <select
            value={status}
            aria-label="反馈状态"
            onChange={(e) => {
              filter(e.target.value)
              setPage(0)
            }}
          >
            <option value="">全部状态</option>
            <option value="pending">待处理</option>
            {choices(decisions)}
          </select>
        </div>
        <Load state={entries} />
        {!row && <Alert error={action.error} />}
        {filtered && !filtered.length && <Empty>暂无匹配反馈</Empty>}
        {filtered?.slice(page * 10, page * 10 + 10).map((v) => (
          <article key={v.feedback_id} className="between listRow">
            <div>
              <strong>{ratings[v.rating]}</strong>
              <small>{stamp(v.created_at)}</small>
              <p>{v.correction}</p>
            </div>
            <div className="actions">
              <Badge value={v.status} />
              {v.status === 'adopted' ? (
                <button
                  disabled={action.busy}
                  onClick={() =>
                    action.run(
                      () => write('/feedback/' + path(v.feedback_id) + '/retests'),
                      (r) => navigate(runPath(r.run_id)),
                    )
                  }
                >
                  复测
                </button>
              ) : (
                v.status !== 'rejected' && (
                  <button
                    onClick={() => {
                      select(v)
                      setDecision('needs_info')
                    }}
                  >
                    处理
                  </button>
                )
              )}
            </div>
          </article>
        ))}
        <Pager page={page} count={filtered?.length || 0} set={setPage} />
      </section>
      {row && (
        <Dialog title="处理反馈" close={() => select(undefined)}>
          <p>{row.correction || ratings[row.rating]}</p>
          <form className="stack" onSubmit={submit}>
            <Field name="处理决定">
              <select value={decision} onChange={(e) => setDecision(e.target.value)}>
                {choices(decisions)}
              </select>
            </Field>
            <Field name="理由">
              <textarea rows={3} maxLength={500} name="reason" required />
            </Field>
            {decision === 'adopted' && (
              <>
                <Field name="脱敏后的合成问题">
                  <input name="question" minLength={3} maxLength={300} required />
                </Field>
                <Field name="原文证据短语">
                  <input name="evidence" minLength={2} maxLength={180} required />
                </Field>
              </>
            )}
            <Alert error={action.error} />
            <button className="primary" disabled={action.busy}>
              确认处理
            </button>
          </form>
        </Dialog>
      )}
    </div>
  )
}
