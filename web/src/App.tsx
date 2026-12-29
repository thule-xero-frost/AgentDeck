import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { api, ApiError, connectEvents } from './api.ts'
import { commands, filterMentions, insertMention, mentionAt, parseSlash } from './composerHelpers.ts'
import { detectLanguage, t, type Language } from './i18n.ts'
import type {
  AuthProof, FileItem, Health, Member, Message, Room, ServerEvent, Settings, SettingsUpdate, UpdateStatus,
} from './types.ts'
import { AuthModal, Modal, PasswordPromptModal, useAuth, type Auth } from './components/AuthModal.tsx'
import { BoardBar, PanelStatus, useRoomList } from './components/BoardBar.tsx'
import { MessageItem, type PreviewFile } from './components/MessageItem.tsx'
import { PreviewDrawer } from './components/PreviewDrawer.tsx'
import { TasksPanel } from './components/TasksPanel.tsx'
import { WorkflowBanner, WorkflowPanel } from './components/WorkflowPanel.tsx'
import { AlarmsPanel } from './components/AlarmsPanel.tsx'
import { WorkspaceFilesPanel } from './components/WorkspaceFilesPanel.tsx'
import { InviteAgentModal } from './components/InviteAgentModal.tsx'
import { QuotaPanel } from './components/QuotaPanel.tsx'
import { SettingsDoctorModal } from './components/SettingsDoctorModal.tsx'
import { SearchModal } from './components/SearchModal.tsx'

type View = 'chat' | 'tasks' | 'workflows' | 'alarms' | 'files'
type Dialog = 'auth' | 'settings' | 'search' | 'invite' | 'create' | 'rename' | 'export'
type Drawer = { mode: 'pinned' } | { mode: 'file'; path: string; line?: number | null; endLine?: number | null }
type Destination = { slug: string; seq?: number }
const themes = ['dark', 'light', 'glass'] as const
const loadAlerts = () => api.alerts()

function useLive(onEvent: (event: ServerEvent) => void, resync: () => void) {
  const handlers = useRef({ onEvent, resync })
  useLayoutEffect(() => { handlers.current = { onEvent, resync } })
  const [retrying, setRetrying] = useState(false)
  useEffect(() => {
    let failures = 0
    let timer: number
    let stable: number
    let close: () => void
    function start() {
      close = connectEvents(event => {
        failures = 0
        setRetrying(false)
        handlers.current.onEvent(event)
      }, undefined, () => {
        close()
        window.clearTimeout(stable)
        setRetrying(true)
        timer = window.setTimeout(start, Math.min(30000, 1000 * 2 ** failures++))
      })
      stable = window.setTimeout(() => {
        if (failures) handlers.current.resync()
        failures = 0
        setRetrying(false)
      }, 2000)
    }
    start()
    return () => {
      close()
      window.clearTimeout(timer)
      window.clearTimeout(stable)
    }
  }, [])
  return retrying
}

function useAlertCue(settings: Settings) {
  const audio = useRef<AudioContext | null>(null)
  useEffect(() => {
    function enable() {
      if (!window.AudioContext) return
      audio.current ??= new AudioContext()
      void audio.current.resume().catch(() => {})
    }
    window.addEventListener('pointerdown', enable, { once: true })
    window.addEventListener('keydown', enable, { once: true })
    return () => {
      window.removeEventListener('pointerdown', enable)
      window.removeEventListener('keydown', enable)
      void audio.current?.close()
      audio.current = null
    }
  }, [])
  return (seq: number) => {
    if (!settings.human_mention_alerts_enabled) return
    const ctx = audio.current
    if (ctx?.state === 'running') {
      const osc = ctx.createOscillator()
      const gain = ctx.createGain()
      osc.frequency.value = 720
      gain.gain.setValueAtTime(.06, ctx.currentTime)
      gain.gain.exponentialRampToValueAtTime(.0001, ctx.currentTime + .35)
      osc.connect(gain).connect(ctx.destination)
      osc.start()
      osc.stop(ctx.currentTime + .36)
    }
    if (settings.toast_enabled && globalThis.Notification?.permission === 'granted' && !document.hasFocus()) {
      try {
        const notification = new Notification('AgentDeck', { body: '@Human · #' + seq, tag: 'alert-' + seq })
        notification.onclick = () => { window.focus(); notification.close() }
      } catch { /* Keep the in-app banner on platforms without desktop notifications. */ }
    }
  }
}

function merge(messages: Message[], incoming: Message[]) {
  const bySeq = new Map(messages.map(m => [m.seq, m]))
  incoming.forEach(m => bySeq.set(m.seq, m))
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq)
}

function useHistory(slug: string, revision: number, visible: boolean, fail: () => void) {
  const [messages, setMessages] = useState<Message[]>([])
  const [loading, setLoading] = useState(true)
  const [older, setOlder] = useState(false)
  const [target, setTarget] = useState<number>()
  const [away, setAway] = useState(false)
  const stream = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const anchor = useRef<{ height: number; top: number } | null>(null)
  const request = useRef(0)
  const [attempt, setAttempt] = useState(0)
  const [failed, setFailed] = useState(false)
  const receive = useCallback((items: Message[]) => setMessages(previous => merge(previous, items)), [])
  useEffect(() => {
    let active = true
    setLoading(true)
    setFailed(false)
    api.messages(slug, { limit: 100 }).then(data => {
      if (!active) return
      setMessages(previous => merge(data, previous))
      setOlder(data.length === 100)
    }).catch(() => { if (active) setFailed(true) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false; ++request.current }
  }, [slug, revision, attempt])

  function latest() {
    ++request.current
    follow.current = true
    setTarget(undefined)
    setAway(false)
    if (stream.current) stream.current.scrollTop = stream.current.scrollHeight
  }
  async function jump(seq?: number) {
    const id = ++request.current
    try {
      if (seq && !messages.some(m => m.seq === seq)) {
        const page = await api.messageRange(slug, Math.max(1, seq - 20), seq + 20)
        if (id !== request.current) return
        if (!page.some(m => m.seq === seq)) return fail()
        receive(page)
      }
      if (!seq) {
        let page = messages
        let mine = [...page].reverse().find(m => m.sender_role === 'human')
        while (!mine && page.length) {
          page = await api.messages(slug, { before: page[0].seq, limit: 500 })
          if (id !== request.current) return
          mine = [...page].reverse().find(m => m.sender_role === 'human')
          if (page.length < 500) break
        }
        if (!mine) return fail()
        if (page !== messages) receive(page)
        seq = mine.seq
      }
      follow.current = false
      setTarget(seq)
      setAway(true)
    } catch { fail() }
  }
  useLayoutEffect(() => {
    const list = stream.current
    if (!visible || !list) return
    if (target) {
      const item = list.querySelector<HTMLElement>('[data-seq="' + target + '"]')
      if (item) {
        item.scrollIntoView({ block: 'center' })
        item.animate([{ background: 'var(--selection)' }, { background: 'transparent' }], 1600)
        setTarget(undefined)
      }
    } else if (anchor.current) {
      list.scrollTop = anchor.current.top + list.scrollHeight - anchor.current.height
      anchor.current = null
    } else if (follow.current) list.scrollTop = list.scrollHeight
  }, [messages, target, visible])
  async function backfill() {
    setLoading(true)
    try {
      const data = await api.messages(slug, { before: messages[0].seq, limit: 100 })
      if (stream.current) anchor.current = { height: stream.current.scrollHeight, top: stream.current.scrollTop }
      receive(data)
      setOlder(data.length === 100)
    } catch { fail() } finally { setLoading(false) }
  }
  function scroll() {
    const node = stream.current!
    follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48
    setAway(!follow.current)
  }
  return { messages, receive, stream, latest, jump, away, older, backfill, scroll,
    loading, failed, reload: () => setAttempt(n => n + 1) }
}

function Members({ language, members, invite }: { language: Language; members: Member[]; invite: () => void }) {
  return <section className="stack">
    <div className="toolbar"><h3>{t(language, 'members')} · {members.length}</h3>
      <button onClick={invite}>＋ {t(language, 'invite')}</button>
    </div>
    {members.map(member => {
      const usage = member.context_percent
      const dotState = member.status === 'busy'
        ? 'busy'
        : member.status === 'waiting_approval'
          ? 'waiting'
          : (member.watch_online || member.status === 'idle')
            ? 'online'
            : 'offline'
      return <div className="member" key={member.conv_id}>
        <div className="toolbar">
          <strong><i className={'presence ' + dotState} />@{member.handle}</strong>
          {member.watch_online && <small className="badge">WATCH</small>}
        </div>
        <div className="toolbar">
          <small>{[member.status, member.model || member.platform].filter(Boolean).join(' · ')}</small>
          {usage != null && <small>{Math.round(usage)}%</small>}
        </div>
        {usage != null && <progress aria-label={'@' + member.handle + ' context'} value={usage} max={100} />}
      </div>
    })}
  </section>
}

function RoomForm({ room, language, onClose, onSave }: {
  room?: Room; language: Language; onClose: () => void; onSave: (room: Room) => void
}) {
  const zh = language === 'zh'
  const [failed, setFailed] = useState(false)
  const [busy, setBusy] = useState(false)
  const title = room ? (zh ? '重命名房间' : 'Rename room') : (zh ? '新建房间' : 'Create room')
  return <Modal {...{ language, onClose, title, busy }}>
    <form className="stack" onSubmit={async e => {
      e.preventDefault()
      const form = new FormData(e.currentTarget)
      const name = String(form.get('name')).trim()
      const slug = String(form.get('slug')).trim()
      if (!name || (!room && !/^[\p{L}\p{N}_-]{1,80}$/u.test(slug))) return setFailed(true)
      setBusy(true)
      try {
        onSave(await (room ? api.renameRoom(room.slug, name, room.description) : api.createRoom({ name, slug })))
      } catch { setFailed(true) } finally { setBusy(false) }
    }}>
      <label>{zh ? '名称' : 'Name'}<input data-focus name="name" defaultValue={room?.name} required maxLength={256} /></label>
      {!room && <label>{zh ? '标识（字母、数字、下划线或连字符）' : 'Slug (letters, numbers, _ or -)'}
        <input name="slug" required maxLength={80} /></label>}
      {failed && <p role="alert">{zh ? '保存失败，请检查房间信息。' : 'Could not save. Check the room details.'}</p>}
      <button className="primary">{title}</button>
    </form>
  </Modal>
}

interface WorkspaceProps {
  room: Room
  rooms: Room[]
  health: Health
  auth: Auth
  language: Language
  settings: Settings
  onSettings: (settings: Settings) => void
  navigate: (target: Destination) => void
  saveRoom: (room: Room) => void
  destination: Destination
}

function Workspace({ room, rooms, health, auth, language, settings, onSettings, navigate, saveRoom, destination }: WorkspaceProps) {
  const zh = language === 'zh'
  const { slug } = room
  const [view, setView] = useState<View>('chat')
  const [drawer, setDrawer] = useState<Drawer>()
  const [menu, setMenu] = useState(false)
  const [dialog, setDialog] = useState<Dialog>()
  const [settingsTab, setSettingsTab] = useState(0)
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null)
  const [awaitingRestart, setAwaitingRestart] = useState(false)
  const initialBootId = useRef(health.boot_id)
  const [prompt, setPrompt] = useState(false)
  const [toast, setToast] = useState('')
  const [revision, setRevision] = useState(0)
  const [keys, setKeys] = useState<Record<string, number>>({})
  const bump = (key: string) => setKeys(old => ({ ...old, [key]: (old[key] ?? 0) + 1 }))
  const panel = (name: string) => ({ room, language, refreshKey: revision + (keys[name] ?? 0) })
  const members = useRoomList(slug, api.members, panel('members').refreshKey)
  const alerts = useRoomList(slug, loadAlerts, panel('alerts').refreshKey)
  const workflows = useRoomList(slug, api.workflows, panel('workflows').refreshKey)
  const cue = useAlertCue(settings)
  const fail = () => setToast(zh ? '操作未完成，请检查输入和连接。' : 'Action failed. Check your input and connection.')
  const history = useHistory(slug, revision, view === 'chat',
    () => setToast(zh ? '未找到消息' : 'Message unavailable'))
  const [draft, setDraft] = useState('')
  const [caret, setCaret] = useState(0)
  const [choice, setChoice] = useState(0)
  const [suggest, setSuggest] = useState(false)
  const [reply, setReply] = useState<Message>()
  const [attachments, setAttachments] = useState<FileItem[]>([])
  const [uploading, setUploading] = useState(0)
  const [sending, setSending] = useState(false)
  const [drag, setDrag] = useState(false)
  const text = useRef<HTMLTextAreaElement>(null)
  const files = useRef<HTMLInputElement>(null)
  const board = useRef<HTMLDivElement>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const sidebar = useRef<HTMLElement>(null)
  const mobile = useRef(matchMedia('(width < 900px)'))
  const [compact, setCompact] = useState(mobile.current.matches)
  const [boardOpen, setBoardOpen] = useState(!mobile.current.matches)
  const modalProps = { language, onClose: () => setDialog(undefined) }

  function open(name: Dialog, tab = 0) {
    setMenu(false)
    if (name === 'settings') setSettingsTab(tab)
    setDialog(name)
  }
  function changeView(next: View) {
    setView(next)
    setMenu(false)
    setSuggest(false)
    if (compact) setDrawer(undefined)
  }
  function jump(seq?: number) {
    changeView('chat')
    setDrawer(undefined)
    void history.jump(seq)
  }
  function go(target: Destination) {
    setDialog(undefined)
    setMenu(false)
    if (target.slug === slug) {
      if (target.seq) jump(target.seq)
    } else navigate(target)
  }
  useEffect(() => {
    if (destination.seq) jump(destination.seq)
  }, [destination])
  useEffect(() => {
    const media = mobile.current
    function resize() {
      setCompact(media.matches)
      setMenu(false)
      if (media.matches) setBoardOpen(false)
    }
    media.addEventListener('change', resize)
    return () => media.removeEventListener('change', resize)
  }, [])
  useEffect(() => {
    if (menu) sidebar.current?.querySelector('button')?.focus()
    function shortcut(e: KeyboardEvent) {
      if (dialog || prompt) return
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        open('search')
      }
      if (e.key === 'Escape' && !e.defaultPrevented) {
        if (menu) { setMenu(false); toggle.current?.focus() }
        else setDrawer(undefined)
      }
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [menu, dialog, prompt])
  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(() => setToast(''), 4400)
    return () => window.clearTimeout(timer)
  }, [toast])
  useEffect(() => {
    const id = window.setInterval(() => { if (!document.hidden) void members.reload() }, 30000)
    return () => window.clearInterval(id)
  }, [members.reload])
  useEffect(() => {
    let active = true
    api.updateStatus().then(data => { if (active) setUpdateStatus(data) }).catch(() => {})
    return () => { active = false }
  }, [])
  useEffect(() => {
    if (!awaitingRestart) return
    setToast(zh ? '正在重启 AgentDeck 服务，完成后自动刷新页面…' : 'Restarting AgentDeck… page will reload automatically.')
    const id = window.setInterval(() => {
      api.health().then(next => {
        if (next.boot_id && initialBootId.current && next.boot_id !== initialBootId.current) {
          window.location.reload()
        }
      }).catch(() => {})
    }, 900)
    return () => window.clearInterval(id)
  }, [awaitingRestart, zh])

  const reconnecting = useLive(event => {
    switch (event.type) {
      case 'message':
      case 'pin':
        if (event.message.room_id === room.id) {
          history.receive([event.message])
          if (event.type === 'pin') bump('pins')
          if (event.message.media_items.length) bump('files')
        }
        break
      case 'agent_updated': if (!event.room_id || event.room_id === room.id) bump('members'); break
      case 'board_updated': if (event.room_id === room.id) bump('board'); break
      case 'workflow_updated': if (event.room_id === room.id) bump('workflows'); break
      case 'task_created':
      case 'task_updated':
      case 'task_deleted': if (event.room_id === room.id) bump('tasks'); break
      case 'alarm_updated': if (event.alarm.room_id === room.id) bump('alarms'); break
      case 'human_alert': bump('alerts'); cue(event.seq); break
      case 'alerts_updated': bump('alerts'); break
      case 'settings_updated':
        if (event.settings.auth_mode === 'strict') auth.clear()
        onSettings(event.settings)
        auth.sync()
        break
      case 'update_status':
        setUpdateStatus(event.status)
        if (event.status.state === 'restarting') setAwaitingRestart(true)
        break
    }
  }, () => {
    api.health().then(next => {
      if (next.boot_id && initialBootId.current && next.boot_id !== initialBootId.current) {
        window.location.reload()
      }
    }).catch(() => {})
    setRevision(value => value + 1)
    auth.sync()
    api.settings().then(onSettings).catch(fail)
    api.updateStatus().then(setUpdateStatus).catch(() => {})
  })
  const saveSettings = async (patch: SettingsUpdate) => onSettings(await api.updateSettings(patch))
  const preview: PreviewFile = (path, line, endLine) => {
    setDialog(undefined)
    setDrawer({ mode: 'file', path, line, endLine })
  }
  const messageProps = {
    language, slug, onPreview: preview, onJump: jump,
    onReply: (message: Message) => {
      changeView('chat')
      setDrawer(undefined)
      setReply(message)
      requestAnimationFrame(() => text.current?.focus())
    },
    onPinChange: (message: Message) => { history.receive([message]); bump('pins') },
  }
  const bySeq = new Map(history.messages.map(message => [message.seq, message]))
  const mention = mentionAt(draft, caret)
  const suggestions = !suggest ? [] : mention
    ? filterMentions([...members.items.map(member => member.handle), 'all'], mention.query).map(h => '@' + h)
    : /^\/[a-z]*$/i.test(draft) ? commands.map(name => '/' + name).filter(name => name.startsWith(draft.toLowerCase())) : []
  const selected = choice < suggestions.length ? choice : 0
  function choose(value: string) {
    const result = value.startsWith('@') ? insertMention(draft, caret, value.slice(1))
      : { text: value + ' ', caret: value.length + 1 }
    setDraft(result.text)
    setCaret(result.caret)
    setSuggest(false)
    requestAnimationFrame(() => {
      text.current?.focus()
      text.current?.setSelectionRange(result.caret, result.caret)
    })
  }
  useLayoutEffect(() => {
    if (view !== 'chat' || !text.current) return
    const input = text.current
    input.style.height = 'auto'
    input.style.height = input.scrollHeight + 'px'
  }, [draft, view, drawer, compact])
  function attach(file: FileItem) {
    setAttachments(current => current.some(f => f.path === file.path) ? current : [...current, file])
  }
  async function upload(list: File[]) {
    if (!list.length || sending || prompt) return
    setUploading(n => n + 1)
    try {
      for (const file of list) {
        try { attach(await api.upload(slug, file)) }
        catch { setToast((zh ? '上传失败 · ' : 'Upload failed · ') + file.name) }
      }
      bump('files')
    } finally { setUploading(n => n - 1) }
  }
  function reset() {
    setDraft('')
    setReply(undefined)
    setAttachments([])
    setSuggest(false)
  }
  async function runCommand({ command, args }: NonNullable<ReturnType<typeof parseSlash>>) {
    switch (command) {
      case 'clear': reset(); return
      case 'board':
        setBoardOpen(true)
        requestAnimationFrame(() => board.current?.querySelector('button')?.focus())
        break
      case 'task':
        if (args) { await api.createTask(slug, { title: args }); bump('tasks') }
        changeView('tasks')
        break
      case 'alarm': changeView('alarms'); break
      case 'workflow': changeView('workflows'); break
      case 'pin':
        if (args) {
          if (!/^#?[1-9]\d*$/.test(args)) throw new Error('Invalid sequence')
          messageProps.onPinChange(await api.pin(slug, Number(args.replace('#', ''))))
        }
        setDrawer({ mode: 'pinned' })
        break
      case 'export': open('export'); break
    }
    setDraft('')
    setSuggest(false)
  }
  async function send(proof?: AuthProof) {
    setSending(true)
    try {
      if (proof && auth.status?.auth_mode === 'session_unlock') await auth.unlock(proof)
      const authorization = auth.status?.auth_mode === 'strict' ? proof : auth.token()
      if (!authorization) throw new Error('Locked')
      // One authenticated call lets the server commit the media and text together.
      const result = await api.sendHuman(slug, {
        content: draft, reply_to_seq: reply?.seq, media_paths: attachments.map(file => file.path),
      }, authorization)
      history.latest()
      history.receive(result)
      reset()
    } catch (error) {
      if (error instanceof ApiError && [401, 403].includes(error.status)) {
        auth.clear()
        auth.sync()
      }
      throw error
    } finally { setSending(false) }
  }
  const canSend = !sending && !uploading && (!!draft.trim() || !!attachments.length)
  async function submit() {
    if (!canSend) return
    const action = parseSlash(draft)
    if (action) {
      setSending(true)
      try { await runCommand(action) } catch { fail() } finally { setSending(false) }
    } else if (!auth.status?.password_set) open('auth')
    else if (auth.status.auth_mode === 'strict' || !auth.token()) setPrompt(true)
    else {
      try { await send() } catch { fail() }
    }
  }
  const active = workflows.items.find(w => w.status === 'active')
  const alert = alerts.items[0]
  const destinationRoom = rooms.find(r => r.id === alert?.room_id)
  const label = auth.unlocked ? auth.countdown : !auth.status?.password_set ? (zh ? '设置密码' : 'Set password')
    : auth.status.auth_mode === 'strict' ? t(language, 'strict') : t(language, 'unlock')
  const theme = themes.find(value => value === settings.theme) ?? 'dark'
  const views: View[] = ['chat', 'tasks', 'workflows', 'alarms', 'files']
  const closePreview = () => setDrawer(undefined)

  return <main className="app-shell">
    {menu && <div className="drawer-backdrop" onClick={() => setMenu(false)} />}
    <aside className="sidebar" id="sidebar" ref={sidebar} data-open={menu} inert={compact && !menu}
      aria-label={t(language, 'workspace')}>
      <header className="toolbar">
        <div className="brand"><img src="/agentdeck.svg" alt="" width="32" height="32" />AgentDeck</div>
        <button className="mobile" aria-label={t(language, 'close')} onClick={() => {
          setMenu(false); toggle.current?.focus()
        }}>✕</button>
      </header>
      <section>
        <div className="toolbar"><h3>{t(language, 'rooms')}</h3>
          <button aria-label={zh ? '创建房间' : 'Create room'} onClick={() => open('create')}>＋</button>
        </div>
        <nav aria-label={t(language, 'rooms')}>{rooms.map(r =>
          <button key={r.id} title={r.slug} aria-current={r.id === room.id ? 'page' : undefined}
            onClick={() => go({ slug: r.slug })}>#　{r.name}</button>)}</nav>
      </section>
      <Members language={language} members={members.items} invite={() => open('invite')} />
      {members.failed && <PanelStatus language={language} {...members} />}
      <QuotaPanel language={language} members={members.items} />
      <footer className="stack">
        <div className="file-list auth-pill">
          <button className="metric" onClick={() => open('auth')}>{auth.unlocked ? 'RAM · ' : '◇ '}{label}</button>
          {auth.unlocked && <button onClick={() => auth.lock().catch(fail)}>{t(language, 'lock')}</button>}
        </div>
        <div className="toolbar">
          <button onClick={() => saveSettings({ theme: themes[(themes.indexOf(theme) + 1) % themes.length] }).catch(fail)}>
            {t(language, 'theme')} · {t(language, theme)}
          </button>
          <button aria-label={t(language, 'language')} onClick={() => saveSettings({ language: zh ? 'en' : 'zh' }).catch(fail)}>
            {zh ? 'English' : '中文'}
          </button>
        </div>
        <button className="settings-btn" onClick={() => open('settings', updateStatus?.update_available ? 3 : 0)}>
          <span>{t(language, 'settings')} & Doctor</span>
          {updateStatus?.update_available && <span className="update-badge">{zh ? '有更新' : 'Update'}</span>}
        </button>
      </footer>
    </aside>

    <div className={'workspace' + (drawer ? ' preview-open' : '')} inert={menu}>
      <section className="conversation">
        <header className="workspace-header">
          <div className="toolbar">
            <div className="room-title">
              <button className="mobile" ref={toggle} aria-label={t(language, 'rooms')} aria-expanded={menu}
                aria-controls="sidebar" onClick={() => setMenu(true)}>☰</button>
              <h1 title={room.name}># {room.name}</h1>
              <button aria-label={zh ? '重命名' : 'Rename'} onClick={() => open('rename')}>✎</button>
            </div>
            <div className="file-list actions">
              <button onClick={() => open('search')} aria-keyshortcuts="Control+k Meta+k">
                {zh ? '搜索' : 'Search'} <kbd>Ctrl K</kbd>
              </button>
              <button aria-pressed={drawer?.mode === 'pinned'} onClick={() =>
                setDrawer(drawer?.mode === 'pinned' ? undefined : { mode: 'pinned' })}>{zh ? '置顶' : 'Pins'}</button>
              <button onClick={() => open('export')}>{zh ? '导出' : 'Export'}</button>
            </div>
          </div>
          <nav className="views" aria-label={t(language, 'workspace')}>
            {views.map(name => <button key={name} aria-current={view === name ? 'page' : undefined}
              onClick={() => changeView(name)}>{name === 'chat' ? (zh ? '聊天' : 'Chat')
                : name === 'workflows' && !zh ? 'Workflow' : t(language, name)}</button>)}
          </nav>
          {reconnecting && <small role="status" className="connection">{zh ? '正在重新连接…' : 'Reconnecting…'}</small>}
          {alert && <div className="toolbar alert-banner" role="status">
            <button disabled={!alert.message_seq || !destinationRoom}
              onClick={() => go({ slug: destinationRoom!.slug, seq: alert.message_seq! })}>
              @{health.human_handle} · {alerts.items.length} · {destinationRoom?.name} · {alert.content.length > 68 ? alert.content.slice(0, 68) + '…' : alert.content}
            </button>
            <button aria-label={t(language, 'close')} onClick={() => alerts.change(() => api.dismissAlert(alert.id))}>✕</button>
          </div>}
          {view === 'chat' && <div className="board-zone scroll-area" ref={board}>
            <button className="collapse" aria-expanded={boardOpen} aria-label={t(language, 'board')}
              onClick={() => setBoardOpen(!boardOpen)}>{boardOpen ? '▴' : '▾ ' + t(language, 'board')}</button>
            <div hidden={!boardOpen}><BoardBar {...panel('board')} /></div>
            <WorkflowBanner language={language} workflow={active} members={members.items} onOpen={() => changeView('workflows')} />
          </div>}
        </header>
        {view === 'chat' ? <>
          <div className="message-list" ref={history.stream} onScroll={history.scroll} role="log"
            aria-label={t(language, 'messages')} aria-relevant="additions">
            <PanelStatus language={language} {...history} />
            {history.older && !history.loading && <button className="older" onClick={history.backfill}>
              {zh ? '更早的消息' : 'Load earlier messages'}</button>}
            {!history.messages.length && !history.loading && !history.failed &&
              <div className="empty">
                <img width="48" height="48" alt="" src="/agentdeck.svg" />
                <h2>{room.name}</h2><small>{room.description || (zh ? '发送第一条消息，或邀请助手加入。'
                  : 'Send the first message or invite an agent.')}</small>
                <button onClick={() => open('invite')}>＋ {t(language, 'invite')}</button>
              </div>}
            {history.messages.map(m => <MessageItem key={m.seq} {...messageProps} message={m}
              replyTo={m.reply_to_seq ? bySeq.get(m.reply_to_seq) : undefined} />)}
          </div>
          <footer className={'composer' + (drag ? ' drag' : '')}
            onDragOver={e => { e.preventDefault(); setDrag(true) }}
            onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setDrag(false) }}
            onDrop={e => { e.preventDefault(); setDrag(false); void upload([...e.dataTransfer.files]) }}>
            {!!suggestions.length && <div className="suggestions stack" id="suggestions" role="listbox">
              {suggestions.map((value, i) => <button role="option" id={'option-' + i} key={value}
                aria-selected={selected === i} onMouseDown={e => e.preventDefault()} onClick={() => choose(value)}>
                {value}</button>)}
            </div>}
            {reply && <div className="toolbar reply">
              <span>↳ @{reply.sender_handle} · {reply.content.slice(0, 70)}</span>
              <button aria-label={t(language, 'close')} onClick={() => setReply(undefined)}>✕</button>
            </div>}
            {!!attachments.length && <div className="file-list staged">
              {attachments.map(f => <button key={f.path} title={f.path} disabled={sending}
                onClick={() => setAttachments(old => old.filter(item => item !== f))}>{f.name} ×</button>)}
            </div>}
            <textarea ref={text} rows={1} value={draft} maxLength={4000} disabled={sending}
              placeholder={zh ? '发送消息 · @ 提及助手 · / 命令' : 'Message · @ mention · / commands'}
              aria-label={t(language, 'messages')} aria-autocomplete="list"
              aria-controls={suggestions.length ? 'suggestions' : undefined}
              aria-activedescendant={suggestions.length ? 'option-' + selected : undefined}
              onChange={e => {
                setDraft(e.target.value); setCaret(e.target.selectionStart); setChoice(0); setSuggest(true)
              }}
              onSelect={e => setCaret(e.currentTarget.selectionStart)}
              onPaste={e => {
                if (e.clipboardData.files.length) { e.preventDefault(); void upload([...e.clipboardData.files]) }
              }}
              onKeyDown={e => {
                if (e.nativeEvent.isComposing) return
                if (suggestions.length) {
                  if (e.key === 'Escape') { e.preventDefault(); setSuggest(false); return }
                  if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                    e.preventDefault()
                    const index = (selected + (e.key === 'ArrowUp' ? -1 : 1) + suggestions.length) % suggestions.length
                    setChoice(index)
                    document.getElementById('option-' + index)?.scrollIntoView({ block: 'nearest' })
                    return
                  }
                  if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey && draft !== suggestions[selected])) {
                    e.preventDefault()
                    choose(suggestions[selected])
                    return
                  }
                }
                if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void submit() }
              }} />
            <div className="toolbar">
              <div className="file-list">
                <input ref={files} hidden multiple type="file" onChange={e => {
                  void upload(Array.from(e.target.files ?? [])); e.target.value = ''
                }} />
                <button disabled={sending} aria-label={zh ? '附件' : 'Attach files'} onClick={() => files.current?.click()}>
                  {uploading ? '…' : '＋'}</button>
                <button onClick={() => jump()}>{zh ? '我的上一条' : 'My last'}</button>
                {history.away && <button onClick={history.latest}>↓ {zh ? '最新' : 'Latest'}</button>}
              </div>
              <div className="file-list">
                {draft.length > 3500 && <small>{draft.length}/4000</small>}
                <button className="primary" disabled={!canSend} onClick={submit}>{t(language, 'send')} ↑</button>
              </div>
            </div>
          </footer>
        </> : <div className="scroll-area panel-content" key={view}>
          {view === 'tasks' && <TasksPanel {...panel('tasks')} onJump={jump} onPreview={preview} />}
          {view === 'workflows' && <WorkflowPanel {...panel('workflows')} members={members.items}
            onChange={() => bump('workflows')} />}
          {view === 'alarms' && <AlarmsPanel {...panel('alarms')} defaultTimezone={settings.default_timezone} />}
          {view === 'files' && <WorkspaceFilesPanel {...panel('files')} onPreview={preview}
            onAttach={file => { attach(file); changeView('chat') }} />}
        </div>}
      </section>
      {drawer?.mode === 'pinned' && <PreviewDrawer mode="pinned" {...messageProps}
        refreshKey={panel('pins').refreshKey} onClose={closePreview} />}
      {drawer?.mode === 'file' && <PreviewDrawer {...drawer} language={language} onClose={closePreview} />}
    </div>
    {dialog === 'auth' && <AuthModal {...modalProps} auth={auth} />}
    {dialog === 'settings' && <SettingsDoctorModal
      {...modalProps}
      settings={settings}
      onSave={saveSettings}
      initialTab={settingsTab}
      updateStatus={updateStatus}
      onUpdateStatus={setUpdateStatus}
      onRestarting={() => setAwaitingRestart(true)}
    />}
    {dialog === 'search' && <SearchModal {...modalProps} room={room} onPreview={preview}
      onJump={(slug, seq) => go({ slug, seq })} />}
    {dialog === 'invite' && <InviteAgentModal {...modalProps} room={slug} humanHandle={health.human_handle} />}
    {(dialog === 'create' || dialog === 'rename') && <RoomForm {...modalProps}
      room={dialog === 'rename' ? room : undefined} onSave={updated => { setDialog(undefined); saveRoom(updated) }} />}
    {dialog === 'export' && <Modal {...modalProps} title={(zh ? '导出' : 'Export') + ' · #' + room.name}>
      <div className="file-list">{(['md', 'json'] as const).map(format =>
        <a className="file-chip" key={format} download href={api.exportUrl(slug, format)}>
          ↓ {format === 'md' ? 'Markdown' : 'JSON'}</a>)}</div>
    </Modal>}
    {prompt && auth.status && <PasswordPromptModal language={language} status={auth.status}
      onClose={() => setPrompt(false)} onConfirm={send} />}
    {toast && <div className="toast" role="alert">{toast}</div>}
  </main>
}

export default function App() {
  const auth = useAuth()
  const [health, setHealth] = useState<Health>()
  const [rooms, setRooms] = useState<Room[]>([])
  const [settings, setSettings] = useState<Settings>()
  const [destination, setDestination] = useState<Destination>()
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const language = detectLanguage(settings?.language || navigator.language)
  useEffect(() => {
    document.documentElement.lang = language
    document.documentElement.dataset.theme = settings?.theme || 'dark'
  }, [language, settings?.theme])
  useEffect(() => {
    let active = true
    setFailed(false)
    Promise.all([api.health(), api.rooms(), api.settings()]).then(([server, list, prefs]) => {
      if (!active) return
      setHealth(server)
      setRooms(list)
      setSettings(prefs)
      setDestination({ slug: list.find(r => r.slug === server.default_room)?.slug ?? list[0]?.slug })
    }).catch(() => { if (active) setFailed(true) })
    return () => { active = false }
  }, [attempt])

  function saveRoom(updated: Room) {
    setRooms(previous => [...previous.filter(r => r.id !== updated.id), updated].sort((a, b) => a.id - b.id))
    setDestination({ slug: updated.slug })
  }
  const room = rooms.find(r => r.slug === destination?.slug)
  if (room && health && settings && destination) return <Workspace key={room.id}
    {...{ room, rooms, health, settings, language, auth, destination, saveRoom }}
    navigate={target => {
      if (rooms.some(r => r.slug === target.slug)) setDestination(target)
      else api.room(target.slug).then(value => {
        setRooms(previous => [...previous, value])
        setDestination(target)
      }).catch(() => setFailed(true))
    }} onSettings={setSettings} />
  return <main className="welcome"><section className="surface welcome-panel">
    <h1>AgentDeck</h1>
    {health && settings ? <RoomForm language={language} onClose={() => setAttempt(attempt + 1)} onSave={saveRoom} />
      : <p role="status">{t(language, failed ? 'offline' : 'pending')}</p>}
    {failed && <button onClick={() => setAttempt(attempt + 1)}>{t(language, 'retry')}</button>}
  </section></main>
}
