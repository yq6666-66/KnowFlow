import { createRoot } from 'react-dom/client'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  BrowserRouter,
  Routes,
  Route,
  Link,
  NavLink,
  Navigate,
  useLocation,
  useNavigate,
  matchPath,
} from 'react-router-dom'
import {
  ChartNoAxesColumn,
  ChevronRight,
  Library,
  LogOut,
  Menu,
  MessageSquareText,
  ShieldCheck,
  Fingerprint,
  UserRound,
  Search,
  SquarePen,
  X,
  History,
} from 'lucide-react'
import { ApiError, Auth, path, read, useAction, useList, write, type Account } from './api'
import { Alert, Load, Title, roles } from './ui'
import Chat from './Chat'
import { Knowledge, Document, Job } from './Knowledge'
import { Compare, Datasets, Results, Review, Trace, Feedback } from './Eval'
import { Access, Versions } from './Admin'
import './style.css'

const sections = [
  { name: '身份验证', icon: Fingerprint, url: '/login' },
  { name: '问答工作台', icon: MessageSquareText, url: '/chat' },
  { name: '知识库', icon: Library, url: '/knowledge' },
  { name: '评测中心', icon: ChartNoAxesColumn, url: '/evaluations/compare' },
  { name: '系统管理', icon: ShieldCheck, url: '/admin/access' },
]
const scopes: Record<string, string> = {
  employee: '查询制度、查阅原文与整理草稿',
  maintainer: '上传文档、更新版本与管理发布',
  evaluator: '对比检索效果、复核样例与反馈',
  restricted: '仅查看获准的公开资料',
  admin: '配置权限、模型与提示词版本',
}
const routes = [
  { url: '/chat/:id?', section: 1, name: '问答工作台', element: <Chat /> },
  { url: '/knowledge', section: 2, name: '知识库与原文', element: <Knowledge /> },
  { url: '/documents/:id', section: 2, name: '文档与版本', element: <Document /> },
  { url: '/jobs/:id', section: 2, name: '处理任务', element: <Job /> },
  { url: '/evaluations/compare', section: 3, name: '实验对比', element: <Compare /> },
  { url: '/evaluations/datasets', section: 3, name: '评测题集', element: <Datasets /> },
  { url: '/evaluations/runs/:id', section: 3, name: '运行结果', element: <Results /> },
  { url: '/evaluations/runs/:id/cases/:caseId', section: 3, name: '单题复核', element: <Review /> },
  { url: '/traces/:id', section: 1, name: '请求追踪', element: <Trace /> },
  { url: '/feedback', section: 3, name: '反馈与复测', element: <Feedback /> },
  { url: '/admin/access', section: 4, name: '授权管理', element: <Access /> },
  { url: '/admin/connections', section: 4, name: '模型与工具', element: <Versions /> },
  { url: '/admin/prompts/:role?', section: 4, name: '提示词版本', element: <Versions prompts /> },
]
function Login({ login }: { login: (account: Account) => void }) {
  const accounts = useList('/auth/accounts')
  const action = useAction()
  const [active, setActive] = useState('')
  const current = accounts.data?.items.find((item) => item.user_id === active) || accounts.data?.items[0]
  return (
    <div className="page login">
      <Title section={0} title="登录与身份" sub="内部演示账号 · 合成资料" />
      <div className="loginCard">
        <section className="identity">
          <div className="avatar">{current?.name?.slice(0, 1) || <UserRound />}</div>
          <h2>{current?.name || 'KnowFlow'}</h2>
          <div>{roles[current?.role] || '演示空间'}</div>
          <dl>
            <dt>工作区</dt>
            <dd>KnowFlow 演示空间</dd>
            <dt>访问范围</dt>
            <dd>{scopes[current?.role] || '请选择身份'}</dd>
          </dl>
        </section>
        <section className="stack">
          <div>
            <h2>选择演示身份</h2>
            <div className="sub">选择一个账号进入对应工作区</div>
          </div>
          <Load state={accounts} />
          <Alert error={action.error} />
          <div className="accounts">
            {accounts.data?.items.map((user) => (
              <button
                key={user.user_id}
                disabled={action.busy}
                onMouseEnter={() => setActive(user.user_id)}
                onFocus={() => setActive(user.user_id)}
                className={current === user ? 'chosen' : ''}
                onClick={() =>
                  action.run(() => write<Account>('/auth/login', { user_id: user.user_id }), login)
                }
              >
                <span className="avatar">{user.name?.slice(0, 1)}</span>
                <span>
                  <strong>{user.name}</strong>
                  <small>{roles[user.role]}</small>
                </span>
                <ChevronRight />
              </button>
            ))}
          </div>
        </section>
      </div>
    </div>
  )
}
function HistoryList() {
  const sessions = useList('/sessions')
  const [term, setTerm] = useState('')
  useEffect(() => {
    const refresh = () => sessions.reload()
    window.addEventListener('session-change', refresh)
    return () => window.removeEventListener('session-change', refresh)
  }, [])
  const entries = sessions.data?.items.filter((s) => s.title?.includes(term))
  return (
    <section className="history">
      <div className="between">
        我的会话
        <Link className="icon" to="/chat" title="新建会话">
          <SquarePen />
        </Link>
      </div>
      <label className="search">
        <Search />
        <input
          aria-label="搜索会话"
          placeholder="搜索会话"
          value={term}
          onChange={(e) => setTerm(e.target.value)}
        />
      </label>
      <div className="sessionList">
        {entries?.map((s) => (
          <NavLink key={s.session_id} title={s.title} to={'/chat/' + path(s.session_id)}>
            <History />
            <span>{s.title || '新会话'}</span>
          </NavLink>
        ))}
        {!entries?.length && (
          <small>
            {sessions.error
              ? '会话暂不可用'
              : term
                ? '未找到会话'
                : sessions.loading
                  ? '正在加载'
                  : '暂无历史会话'}
          </small>
        )}
      </div>
    </section>
  )
}
function Workspace({
  user,
  logout,
  login,
}: {
  user?: Account
  logout: () => void
  login: (u: Account) => void
}) {
  const location = useLocation()
  const [open, show] = useState(false)
  const sidebar = useRef<HTMLElement>(null)
  const menuButton = useRef<HTMLButtonElement>(null)
  const wasOpen = useRef(false)
  const permitted = user
    ? user.role === 'admin'
      ? [4]
      : user.role === 'evaluator'
        ? [1, 2, 3]
        : [1, 2]
    : [0]
  const first = sections[permitted[0]].url
  const current = routes.find((r) => matchPath(r.url, location.pathname))
  const index = user && current && permitted.includes(current.section) ? current.section : permitted[0]
  const section = sections[index]
  const page = user ? current?.name || section.name : '登录与身份'
  useEffect(() => {
    show(false)
    document.title = page + ' · KnowFlow'
    document.querySelector('main')?.scrollTo(0, 0)
  }, [location, page])
  useLayoutEffect(() => {
    const panel = sidebar.current!
    if (!open) {
      if (wasOpen.current && menuButton.current?.offsetWidth) menuButton.current.focus()
      wasOpen.current = false
      return
    }
    wasOpen.current = true
    panel.querySelector<HTMLButtonElement>('button.menu')?.focus()
    const narrow = window.matchMedia('(max-width: 860px)')
    const close = () => show(false)
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') close()
      if (e.key !== 'Tab') return
      const items = Array.from(
        panel.querySelectorAll<HTMLElement>('a[href],button:enabled,input:enabled'),
      ).filter((item) => item.tabIndex >= 0 && item.getClientRects().length)
      const first = items[0]
      const last = items.at(-1)
      if (document.activeElement === (e.shiftKey ? first : last) || !panel.contains(document.activeElement)) {
        e.preventDefault()
        const next = e.shiftKey ? last : first
        next?.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    narrow.addEventListener('change', close)
    return () => {
      window.removeEventListener('keydown', onKey)
      narrow.removeEventListener('change', close)
    }
  }, [open])
  return (
    <div className={'shell' + (open ? ' menuOpen' : '')}>
      {open && <button tabIndex={-1} aria-label="关闭菜单" className="scrim" onClick={() => show(false)} />}
      <aside
        ref={sidebar}
        id="workspace-navigation"
        aria-label="工作空间导航"
        role={open ? 'dialog' : undefined}
        aria-modal={open || undefined}
      >
        <div className="brand">
          <Link to={first}>
            <img src="/logo.svg" alt="KnowFlow" />
          </Link>
          <button className="icon menu" aria-label="关闭导航" onClick={() => show(false)}>
            <X />
          </button>
        </div>
        <div className="navCaption">{user ? '工作空间' : '身份验证'}</div>
        {user && (
          <nav className="nav">
            {permitted.map((i) => {
              const item = sections[i]
              return (
                <Link
                  key={item.url}
                  className={index === i ? 'active' : ''}
                  to={item.url}
                  title={item.name}
                >
                  <item.icon />
                  <span>{item.name}</span>
                </Link>
              )
            })}
          </nav>
        )}
        {index === 1 && <HistoryList />}
        <div className="spacer" />
        {!user && (
          <div className="account">
            <span className="avatar">
              <UserRound />
            </span>
            <div>
              <strong>登录示例</strong>
              <small>演示身份</small>
            </div>
          </div>
        )}
        {user && (
          <div className="account">
            <span className="avatar">{user.name?.slice(0, 1)}</span>
            <div>
              <strong>{user.name}</strong>
              <small>{roles[user.role]}</small>
            </div>
            <button className="icon" title="退出并切换身份" onClick={logout}>
              <LogOut />
            </button>
          </div>
        )}
      </aside>
      <main inert={open}>
        <header className="bar">
          <button
            ref={menuButton}
            className="icon menu"
            aria-label="打开导航"
            aria-controls="workspace-navigation"
            aria-expanded={open}
            onClick={() => show(true)}
          >
            <Menu />
          </button>
          <img className="compactMark" src="/mark.svg" width={28} alt="KnowFlow" />
          <Link to={section.url}>{index === 1 ? '我的会话' : index === 0 ? '演示环境' : section.name}</Link>
          <ChevronRight />
          <strong>{page}</strong>
          <span className="demo">合成示例</span>
        </header>
        <Routes>
          {!user && <Route path="/login" element={<Login login={login} />} />}
          {user &&
            routes
              .filter(
                (r) =>
                  permitted.includes(r.section) &&
                  (!r.url.startsWith('/traces/') || user.permissions.includes('trace')),
              )
              .map((r) => (
                <Route
                  key={r.url}
                  path={r.url}
                  element={
                    <div key={location.pathname} className="view">
                      {r.element}
                    </div>
                  }
                />
              ))}
          <Route path="*" element={<Navigate replace to={first} />} />
        </Routes>
      </main>
    </div>
  )
}
function App() {
  const [user, setUser] = useState<Account>()
  const [locked, lock] = useState(true)
  const [error, setError] = useState<Error>()
  const [retry, trigger] = useState(0)
  const navigate = useNavigate()
  useEffect(() => {
    let generation = 0
    const reset = () => {
      generation++
      setUser(undefined)
      setError(undefined)
      lock(false)
    }
    async function check(mask = true) {
      const seq = ++generation
      if (mask) lock(true)
      try {
        const updated = await read<Account>('/me')
        if (seq !== generation) return
        if (!user || user.user_id !== updated.user_id || user.scope_revision !== updated.scope_revision) {
          if (user && user.user_id !== updated.user_id) navigate('/', { replace: true })
          else if (user) navigate(window.location.pathname, { replace: true })
          setUser(updated)
        }
        setError(undefined)
        lock(false)
      } catch (e) {
        if (seq !== generation) return
        if (e instanceof ApiError && e.status === 401) reset()
        else {
          setError(e as Error)
          lock(true)
        }
      }
    }
    const verify = () => {
      if (!document.hidden) void check(Boolean(user))
    }
    const conceal = () => {
      generation++
      lock(true)
    }
    const visibility = () => (document.hidden ? conceal() : verify())
    if (!user || locked) void check()
    const timer = window.setInterval(() => {
      if (!document.hidden && user) void check(false)
    }, 30000)
    window.addEventListener('expired', reset)
    window.addEventListener('focus', verify)
    window.addEventListener('pageshow', verify)
    window.addEventListener('online', verify)
    window.addEventListener('offline', verify)
    document.addEventListener('visibilitychange', visibility)
    return () => {
      generation++
      window.clearInterval(timer)
      window.removeEventListener('expired', reset)
      window.removeEventListener('focus', verify)
      window.removeEventListener('pageshow', verify)
      window.removeEventListener('online', verify)
      window.removeEventListener('offline', verify)
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [user, retry])
  async function logout() {
    lock(true)
    try {
      await write('/auth/logout')
      setUser(undefined)
      lock(false)
      navigate('/login')
    } catch (e) {
      setError(e as Error)
    }
  }
  return (
    <>
      {locked && (
        <div className="centerScreen">
          <img src="/mark.svg" alt="KnowFlow" />
          {error ? <Alert error={error} retry={() => trigger((n) => n + 1)} /> : '正在核对登录状态'}
        </div>
      )}
      <div className={locked ? 'concealed' : ''} inert={locked}>
        {(user || !locked) && (
          <Auth.Provider value={user!}>
            <Workspace
              key={user?.user_id + '-' + user?.scope_revision}
              user={user}
              login={setUser}
              logout={logout}
            />
          </Auth.Provider>
        )}
      </div>
    </>
  )
}
createRoot(document.getElementById('root')!).render(
  <BrowserRouter>
    <App />
  </BrowserRouter>,
)
