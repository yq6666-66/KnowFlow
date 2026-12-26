import { useState, type FormEvent } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  ChevronRight,
  Download,
  FileSpreadsheet,
  FileText,
  FolderPlus,
  Plus,
  Search as SearchIcon,
  Trash2,
  UploadCloud,
} from 'lucide-react'
import { base, ongoing, path, stamp, useAction, useList, useLoad, useUser, write, type Row } from './api'
import { Alert, Badge, Dialog, Empty, Field, Load, Metrics, Note, Pager, Title, label } from './ui'
import { ExportReview } from './ExportReview'

const jobRunning = (row: Row) => ongoing(row) || (row.stage === 'cleanup' && row.local_status === 'queued')

function FileIcon({ title }: { title: string }) {
  const ext = title.split('.').pop()?.toLowerCase()
  return <span className={'file ' + ext}>{ext === 'xlsx' ? <FileSpreadsheet /> : <FileText />}</span>
}
function Upload({
  kbId,
  documentId,
  category,
  close,
}: {
  kbId: string
  documentId?: string
  category?: string
  close: () => void
}) {
  const action = useAction()
  const navigate = useNavigate()
  const [file, setFile] = useState<File>()
  const [start, setStart] = useState('')
  function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!file) return
    const body = new FormData(event.currentTarget)
    body.set('file', file)
    if (documentId) body.set('document_id', documentId)
    for (const name of ['effective_from', 'effective_to']) if (!body.get(name)) body.delete(name)
    action.run(
      () => write('/knowledge-bases/' + path(kbId) + '/documents', body),
      (r) => navigate('/jobs/' + path(r.job_id)),
    )
  }
  return (
    <Dialog title={documentId ? '上传新版本' : '上传文档'} close={close}>
      <form className="stack" onSubmit={upload}>
        <label
          className="dropzone"
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault()
            setFile(e.dataTransfer.files[0])
          }}
        >
          <UploadCloud />
          <strong>{file?.name || '选择文件或拖放到此处'}</strong>
          <small>PDF、Word (.docx)、Excel (.xlsx)、Markdown</small>
          <input
            type="file"
            aria-label="选择文档"
            accept=".pdf,.docx,.xlsx,.md,.markdown"
            onChange={(e) => setFile(e.target.files?.[0])}
          />
        </label>
        <Field name="文档分类">
          <input
            name="category"
            readOnly={!!documentId}
            required
            maxLength={60}
            defaultValue={category || '制度文件'}
          />
        </Field>
        <div className="grid2">
          <Field name="生效日（含）">
            <input
              type="date"
              name="effective_from"
              value={start}
              onChange={(e) => setStart(e.target.value)}
            />
          </Field>
          <Field name="失效日（不含）">
            <input type="date" name="effective_to" min={start} />
          </Field>
        </div>
        <small>仅上传合成资料。解析完成后，需核对原文再发布。</small>
        <Alert error={action.error} />
        <button className="primary" disabled={action.busy || !file}>
          {action.busy ? '正在上传…' : '上传并解析'}
        </button>
      </form>
    </Dialog>
  )
}
function Search({ kbId }: { kbId: string }) {
  const action = useAction()
  const [results, setResults] = useState<Row>()
  const [query, setQuery] = useState('')
  const [mode, setMode] = useState('hybrid')
  const [rerank, setRerank] = useState(true)
  return (
    <section className="stack">
      <form
        className="actions"
        onSubmit={(e) => {
          e.preventDefault()
          setResults(undefined)
          action.run(
            () =>
              write('/search', { query: query.trim(), mode, rerank, knowledge_base_ids: [kbId], limit: 5 }),
            setResults,
          )
        }}
      >
        <label className="search grow">
          <SearchIcon />
          <input
            maxLength={500}
            aria-label="检索内容"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="检索已生效的原文片段"
          />
        </label>
        <select aria-label="检索模式" value={mode} onChange={(e) => setMode(e.target.value)}>
          <option value="hybrid">混合检索</option>
          <option value="keyword">关键词检索</option>
          <option value="vector">向量检索</option>
        </select>
        <label>
          <input type="checkbox" checked={rerank} onChange={(e) => setRerank(e.target.checked)} /> 重排序
        </label>
        <button className="primary" disabled={!query.trim() || action.busy}>
          检索
        </button>
      </form>
      <Alert error={action.error} />
      {results && (
        <>
          <small>
            返回 {results.items.length} 条 · 向量 {results.embedding_profile ?? '—'} · 重排{' '}
            {results.reranker ?? '关闭'}
          </small>
          {!results.items.length && <Empty>没有匹配的原文片段</Empty>}
          {results.items.map((r: Row, i: number) => (
            <article className="panel stack" key={r.chunk_id}>
              <div className="between">
                <strong>
                  {i + 1}. {r.title}
                </strong>
                {r.requires_review && <Badge value="pending">需复核</Badge>}
              </div>
              <div className="sub">{r.locator}</div>
              <blockquote>{r.text}</blockquote>
              <small>
                关键词排名 {r.keyword_rank ?? '—'} · 向量排名 {r.vector_rank ?? '—'} · 融合排名{' '}
                {r.fusion_rank ?? '—'} · 重排得分 {r.rerank_score?.toFixed?.(3) ?? '—'}
              </small>
            </article>
          ))}
        </>
      )}
    </section>
  )
}
export function Knowledge() {
  const user = useUser()
  const [params, setParams] = useSearchParams()
  const [modal, show] = useState('')
  const [filter, setFilter] = useState('')
  const [category, setCategory] = useState('')
  const [page, setPage] = useState(0)
  const bases = useList('/knowledge-bases')
  const item = bases.data?.items.find((k) => k.kb_id === params.get('kb')) || bases.data?.items[0]
  const canManage = item?.actions?.includes('manage')
  const endpoint = item ? '/knowledge-bases/' + path(item.kb_id) : null
  const docs = useList(endpoint && endpoint + '/documents')
  const jobs = useList(endpoint && canManage ? endpoint + '/jobs' : null, (data) =>
    data.items.some(jobRunning),
  )
  const tab =
    canManage && params.get('tab') === 'jobs' ? 'jobs' : params.get('tab') === 'search' ? 'search' : 'docs'
  const list = tab === 'jobs' ? jobs : docs
  const counts = docs.data?.items
  const action = useAction()
  const filtered = list.data?.items.filter(
    (r) =>
      (r.filename || r.title || '').toLowerCase().includes(filter.toLowerCase()) &&
      (!category || r.category === category),
  )
  function switchTab(kb: string, next: string) {
    setFilter('')
    setCategory('')
    setPage(0)
    setParams({ kb, tab: next })
  }
  return (
    <div className="page stack">
      <Title section={2} title="知识库与原文" sub={item?.description || '管理知识范围，核对当前有效版本'}>
        {canManage && <button onClick={() => show('edit')}>编辑知识库</button>}
        {user.role === 'maintainer' && (
          <button onClick={() => show('create')}>
            <FolderPlus />
            新建知识库
          </button>
        )}
        {canManage && (
          <button className="primary" onClick={() => show('upload')}>
            <UploadCloud />
            上传文档
          </button>
        )}
      </Title>
      <Load state={bases} />
      {bases.data && !item && <Empty>当前身份暂无可用知识库</Empty>}
      {item && (
        <>
          <nav className="tabs">
            {bases.data?.items.map((k) => (
              <button
                className={item === k ? 'active' : ''}
                onClick={() => switchTab(k.kb_id, tab)}
                key={k.kb_id}
              >
                {k.name}
              </button>
            ))}
          </nav>
          <Metrics
            items={[
              ['文档总数', docs.data?.total ?? counts?.length],
              ['有效文档', counts?.filter((d) => d.active_version_id).length],
              ['分类', counts && new Set(counts.map((d) => d.category)).size],
              ...(canManage
                ? [['处理中', jobs.data?.items.filter(jobRunning).length] as [string, number | undefined]]
                : []),
            ]}
          />
          <div className="panel stack">
            <div className="between">
              <div className="segmented">
                {Object.entries({
                  docs: '文档',
                  ...(canManage ? { jobs: '处理任务' } : {}),
                  search: '原文检索',
                }).map(([k, name]) => (
                  <button
                    className={tab === k ? 'active' : ''}
                    key={k}
                    onClick={() => switchTab(item.kb_id, k)}
                  >
                    {name}
                  </button>
                ))}
              </div>
              {tab !== 'search' && (
                <div className="actions">
                  {tab === 'docs' && (
                    <select
                      aria-label="筛选分类"
                      value={category}
                      onChange={(e) => {
                        setCategory(e.target.value)
                        setPage(0)
                      }}
                    >
                      <option value="">全部分类</option>
                      {Array.from(new Set(counts?.map((d) => d.category)))
                        .filter(Boolean)
                        .map((v) => (
                          <option key={v}>{v}</option>
                        ))}
                    </select>
                  )}
                  <label className="search">
                    <SearchIcon />
                    <input
                      aria-label="搜索文件名"
                      placeholder="搜索文件名"
                      value={filter}
                      onChange={(e) => {
                        setFilter(e.target.value)
                        setPage(0)
                      }}
                    />
                  </label>
                </div>
              )}
            </div>
            {tab === 'search' ? (
              <Search key={item.kb_id} kbId={item.kb_id} />
            ) : (
              <>
                <Load state={list} />
                {filtered && !filtered.length && (
                  <Empty>
                    {filter || category
                      ? '未找到匹配记录'
                      : tab === 'docs'
                        ? '暂时没有文档'
                        : '暂无处理任务'}
                  </Empty>
                )}
                {!!filtered?.length && (
                  <>
                    <div className="tableWrap">
                      <table>
                        <thead>
                          <tr>
                            <th>文件名称</th>
                            <th>{tab === 'docs' ? '分类' : '进度'}</th>
                            <th>状态</th>
                            <th>创建时间</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {filtered.slice(page * 10, page * 10 + 10).map((r) => {
                            const title = r.title || r.filename || '处理任务'
                            const href =
                              tab === 'docs'
                                ? '/documents/' + path(r.document_id)
                                : '/jobs/' + path(r.job_id)
                            return (
                              <tr key={href}>
                                <td>
                                  <Link className="fileLink" to={href}>
                                    <FileIcon title={r.filename || title} />
                                    {r.filename || title}
                                  </Link>
                                </td>
                                <td>{tab === 'docs' ? r.category : r.stage === 'cleanup' ? '第 ' + r.attempt + ' 次核对' : r.progress + '%'}</td>
                                <td>
                                  {r.stage === 'cleanup' ? <CleanupBadge row={r} /> : <Badge value={r.status} />}
                                </td>
                                <td>{stamp(r.created_at)}</td>
                                <td>
                                  <Link to={href}>
                                    查看
                                    <ChevronRight />
                                  </Link>
                                </td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                    <Pager count={filtered.length} page={page} set={setPage} />
                  </>
                )}
              </>
            )}
          </div>
        </>
      )}
      {modal === 'upload' && item && <Upload kbId={item.kb_id} close={() => show('')} />}
      {(modal === 'create' || modal === 'edit') && (
        <Dialog title={modal === 'create' ? '新建知识库' : '编辑知识库'} close={() => show('')}>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault()
              const fields = Object.fromEntries(new FormData(e.currentTarget))
              action.run(
                () =>
                  modal === 'edit' ? write(endpoint!, fields, 'PATCH') : write('/knowledge-bases', fields),
                (data) => {
                  bases.reload()
                  show('')
                  switchTab(data.kb_id, 'docs')
                },
              )
            }}
          >
            <Field name="知识库名称">
              <input
                name="name"
                defaultValue={modal === 'edit' ? item?.name : ''}
                required
                maxLength={80}
              />
            </Field>
            <Field name="用途说明">
              <textarea
                rows={3}
                name="description"
                defaultValue={modal === 'edit' ? item?.description : ''}
                maxLength={500}
              />
            </Field>
            <Alert error={action.error} />
            <button className="primary" disabled={action.busy}>
              {modal === 'create' ? '创建' : '保存'}
            </button>
          </form>
        </Dialog>
      )}
    </div>
  )
}
function Preview({
  version,
  permissions,
  close,
  reload,
}: {
  version: Row
  permissions: string[]
  close: () => void
  reload: () => void
}) {
  const endpoint = '/versions/' + path(version.version_id)
  const preview = useLoad(endpoint + '/preview')
  const action = useAction()
  const [confirm, setConfirm] = useState(false)
  return (
    <Dialog side title={'原文预览 · v' + version.version_no} close={close}>
      <h3>{version.filename}</h3>
      <Load state={preview} />
      {preview.data && (
        <>
          <div className="between">
            <span className="sub">{preview.data.chunks.length} 个片段</span>
            {permissions.includes('download') && (
              <a download href={base + endpoint + '/download'}>
                <Download />
                下载此版本
              </a>
            )}
          </div>
          {preview.data.chunks.map((c: Row) => (
            <article key={c.chunk_id}>
              <div className="between">
                <small>{c.locator}</small>
                {c.requires_review && <Badge value="pending">需复核</Badge>}
              </div>
              <blockquote>{c.text}</blockquote>
            </article>
          ))}
          {version.status === 'ready_for_publish' &&
            permissions.includes('publish') &&
            (confirm ? (
              <>
                <Note warn>将发布 v{version.version_no}，请确认原文和生效区间正确。</Note>
                <button
                  disabled={action.busy}
                  className="primary"
                  onClick={() =>
                    action.run(
                      () =>
                        write(endpoint + '/publish', {
                          expected_attempt: version.attempt,
                          expected_revision: version.revision,
                        }),
                      () => {
                        close()
                        reload()
                      },
                    )
                  }
                >
                  确认发布
                </button>
              </>
            ) : (
              <button className="primary" onClick={() => setConfirm(true)}>
                已核对，准备发布
              </button>
            ))}
          <Alert error={action.error} />
        </>
      )}
    </Dialog>
  )
}
export function Document() {
  const { id } = useParams()
  const endpoint = '/documents/' + path(id)
  const doc = useLoad(endpoint)
  const versions = useList(endpoint + '/versions', (list) => list.items.some(ongoing))
  const bases = useList('/knowledge-bases')
  const item = doc.data
  const permissions: string[] = bases.data?.items.find((k) => k.kb_id === item?.kb_id)?.actions || []
  const [version, preview] = useState<Row>()
  const [review, setReview] = useState<Row>()
  const [upload, setUpload] = useState(false)
  const [edit, setEdit] = useState(false)
  const [deletion, setDeletion] = useState<Row>()
  const action = useAction()
  const navigate = useNavigate()
  function reload() {
    doc.reload()
    versions.reload()
  }
  return (
    <div className="page stack">
      <Load state={doc} />
      <Alert error={bases.error} retry={bases.reload} />
      {item && (
        <>
          <Link to={'/knowledge?kb=' + path(item.kb_id)}>返回知识库</Link>
          <Title section={2} title={item.title} sub={item.category + ' · 创建于 ' + stamp(item.created_at)}>
            {permissions.includes('manage') && (
              <>
                <button onClick={() => setEdit(true)}>编辑分类</button>
                <button className="primary" onClick={() => setUpload(true)}>
                  <Plus />
                  上传新版本
                </button>
              </>
            )}
          </Title>
          <section className="panel stack">
            <div className="between">
              <h2>文档与版本</h2>
              <Badge value={item.status} />
            </div>
            <small>生效区间包含开始日，不含结束日。预览固定到所选版本。</small>
            <Load state={versions} />
            <div className="tableWrap">
              <table>
                <thead>
                  <tr>
                    <th>版本</th>
                    <th>生效区间</th>
                    <th>片段</th>
                    <th>状态</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {versions.data?.items.map((v) => (
                    <tr key={v.version_id}>
                      <td>
                        <strong>v{v.version_no}</strong>
                        <small>{v.filename}</small>
                      </td>
                      <td>
                        {v.effective_from || '不限'} 至 {v.effective_to || '不限'}
                      </td>
                      <td data-label="片段">{v.chunk_count}</td>
                      <td>
                        <Badge value={v.status} />
                      </td>
                      <td>
                        <div className="actions">
                          {!ongoing(v) && !['cancelled', 'failed'].includes(v.status) && (
                            <button className="ghost" onClick={() => preview(v)}>
                              {v.status === 'ready_for_publish' && permissions.includes('publish')
                                ? '核对与发布'
                                : '预览'}
                            </button>
                          )}
                          {v.published_at && permissions.includes('manage') && permissions.includes('publish') && (
                            <button className="ghost" onClick={() => setReview(v)}>
                              外发审核
                            </button>
                          )}
                          {v.job_id && permissions.includes('manage') && (
                            <Link to={'/jobs/' + path(v.job_id)}>任务</Link>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
          {permissions.includes('delete') && (
            <div className="between">
              <small>删除之前会先显示影响范围。</small>
              <button
                className="danger"
                disabled={action.busy}
                onClick={() => action.run(() => write(endpoint + '/deletion-preview'), setDeletion)}
              >
                <Trash2 />
                删除文档
              </button>
            </div>
          )}
          {!edit && !deletion && <Alert error={action.error} />}
          {review && <ExportReview version={review} close={() => setReview(undefined)} />}
          {version && (
            <Preview
              version={version}
              permissions={permissions}
              reload={reload}
              close={() => preview(undefined)}
            />
          )}
          {upload && (
            <Upload
              documentId={id}
              kbId={item.kb_id}
              category={item.category}
              close={() => setUpload(false)}
            />
          )}
          {edit && (
            <Dialog title="编辑分类" close={() => setEdit(false)}>
              <form
                className="stack"
                onSubmit={(e) => {
                  e.preventDefault()
                  const category = new FormData(e.currentTarget).get('category')
                  action.run(
                    () => write(endpoint, { category, expected_revision: item.revision }, 'PATCH'),
                    () => {
                      setEdit(false)
                      reload()
                    },
                    reload,
                  )
                }}
              >
                <Field name="文档分类">
                  <input name="category" defaultValue={item.category} required />
                </Field>
                <Alert error={action.error} />
                <button className="primary" disabled={action.busy}>
                  保存分类
                </button>
              </form>
            </Dialog>
          )}
          {deletion && (
            <Dialog title="确认删除文档" close={() => setDeletion(undefined)}>
              <Note warn>
                将停止访问《{item.title}》全部 {deletion.version_count} 个版本，涉及 {deletion.chunk_count}{' '}
                个片段。
              </Note>
              <Alert error={action.error} />
              <div className="actions">
                <button onClick={() => setDeletion(undefined)}>保留文档</button>
                <button
                  className="danger"
                  disabled={action.busy}
                  onClick={() =>
                    action.run(
                      () =>
                        write(
                          endpoint,
                          { preview_id: deletion.preview_id, expected_revision: deletion.revision },
                          'DELETE',
                        ),
                      (data) => navigate('/jobs/' + path(data.job_id)),
                      () => {
                        setDeletion(undefined)
                        reload()
                      },
                    )
                  }
                >
                  确认删除
                </button>
              </div>
            </Dialog>
          )}
        </>
      )}
    </div>
  )
}
const stages: Record<string, string> = {
  cleanup: '文档清理',
  parse: '文件解析',
  parsing: '文件解析',
  chunk: '片段切分',
  chunking: '片段切分',
  index: '构建索引',
  indexing: '构建索引',
  embedding: '向量编码',
  ready: '等待核对',
  publish: '发布',
}
export function Job() {
  const { id } = useParams()
  const endpoint = '/jobs/' + path(id)
  const job = useLoad(
    endpoint,
    jobRunning,
  )
  const row = job.data
  const action = useAction()
  function update(op: string) {
    action.run(
      () =>
        write(endpoint + '/' + op, { expected_attempt: row?.attempt, expected_revision: row?.revision }),
      job.reload,
      job.reload,
    )
  }
  return (
    <div className="page stack">
      <Load state={job} />
      {row && (
        <>
          <Link to={'/knowledge?tab=jobs&kb=' + path(row.kb_id)}>返回处理任务</Link>
          <Title
            section={2}
            title={row.stage === 'cleanup' ? '文档清理进度' : '文档处理任务'}
            sub={row.filename}
          >
            {(ongoing(row) || row.status === 'ready_for_publish') && (
              <button disabled={action.busy} onClick={() => update('cancel')}>
                取消任务
              </button>
            )}
            {(row.status === 'failed' || row.can_retry) && (
              <button disabled={action.busy} onClick={() => update('retry')}>
                {row.can_retry ? '重试本地清理' : '重试'}
              </button>
            )}
            {row.stage !== 'cleanup' && (
              <Link className="button primary" to={'/documents/' + path(row.document_id)}>
                查看文档与版本
              </Link>
            )}
          </Title>
          <div className="panel stack">
            <div className="between">
              <h2>{stages[row.stage] || label(row.stage)}</h2>
              {row.stage === 'cleanup' ? <CleanupBadge row={row} /> : <Badge value={row.status} />}
            </div>
            {row.stage === 'cleanup' ? (
              <CleanupDetails row={row} />
            ) : (
              <>
                <progress aria-label="任务进度" value={row.progress} max="100" />
                <div className="between">
                  <small>
                    第 {row.attempt} 次尝试 · 创建于 {stamp(row.created_at)}
                  </small>
                  <strong>{row.progress}%</strong>
                </div>
              </>
            )}
            {row.error && <Note warn>{String(row.error)}</Note>}
            {row.status === 'ready_for_publish' && <Note>解析完成，前往文档与版本核对原文后发布。</Note>}
          </div>
          <Alert error={action.error} />
        </>
      )}
    </div>
  )
}

const copies: Record<string, string> = {
  originals: '登记原件',
  derived: '关联结论、摘要与草稿字段',
  releases: '在线发布记录',
  chunks: '片段与双路检索数据',
  indexes: '索引构建记录',
  metadata: '名称与分类',
  feedback_evaluation: '反馈与评测快照',
  backup: '离线备份',
  provider: '外部接收方',
}
const explanations: Record<string, string> = {
  storage: '检查原件卷、挂载与访问权限后重试',
  file_mismatch: '文件与登记不符，核对后重试',
  database: '核对数据库写入状态与关联记录后重试',
  dependency: '先处理前置清理失败',
  needs_receipt: '尚无独立结论',
}
const copyStatus: Record<string, string> = {
  cleared: '已清理',
  failed: '失败',
  deferred: '等待前置项',
  unverified: '待核实',
}

function CleanupBadge({ row }: { row: Row }) {
  if (row.local_status === 'failed') return <Badge value="failed">本地清理失败</Badge>
  if (row.local_status === 'unverified') return <Badge value="unverified">缺少历史回执</Badge>
  return <Badge value={row.status} />
}

function CleanupDetails({ row }: { row: Row }) {
  const current = (row.receipts || []).filter((r: Row) => r.attempt === row.attempt)
  const earlier = (row.receipts || []).filter((r: Row) => r.attempt < row.attempt)
  return (
    <>
      <small>{row.title} · 第 {row.attempt} 次 · 受理于 {stamp(row.created_at)} · 本地核对期限 {stamp(row.check_by)}</small>
      <Note warn={row.local_status !== 'cleared'}>
        文档已停止访问。
        {row.local_status === 'cleared'
          ? '已核对本地清理项，反馈、评测、备份及外部范围仍需核实。'
          : row.local_status === 'failed'
            ? '请根据回执处理问题，再重试本地清理。重试不会恢复文档访问。'
            : row.local_status === 'unverified'
              ? '该历史任务缺少逐项回执，请核对原始审计记录。'
              : '正在等待后台处理。'}
      </Note>
      {!!current.length && <ReceiptTable records={current} />}
      {!!earlier.length && (
        <details>
          <summary>查看历史清理回执</summary>
          <ReceiptTable records={earlier} />
        </details>
      )}
    </>
  )
}

function ReceiptTable({ records }: { records: Row[] }) {
  return (
    <div className="tableWrap">
      <table>
        <thead>
          <tr><th>范围</th><th>状态</th><th>最近核对</th><th>复查说明</th></tr>
        </thead>
        <tbody>
          {records.map((r) => (
            <tr key={r.attempt + '/' + r.scope}>
              <td>{copies[r.scope]}</td>
              <td><Badge value={r.state === 'cleared' ? 'completed' : r.state}>{copyStatus[r.state]}</Badge></td>
              <td>第 {r.attempt} 次 · {stamp(r.checked_at)}</td>
              <td>{explanations[r.reason] || '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
