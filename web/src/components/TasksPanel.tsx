import { useState } from 'react'
import { api, ApiError } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import { rebaseTaskDraft, resolveRoomFilePath, type TaskFormDraft } from '../liveHelpers.ts'
import type { Member, Priority, Task, TaskCreate, TaskPatch, TaskStatus } from '../types.ts'
import { PanelStatus, useRoomList, type RoomPanelProps } from './BoardBar.tsx'
import type { PreviewFile } from './MessageItem.tsx'

const statuses: TaskStatus[] = ['todo', 'in_progress', 'review', 'blocked', 'done']
const priorities: Priority[] = ['low', 'medium', 'high', 'urgent']
const labels = {
  zh: { todo: '待办', in_progress: '进行中', review: '审核中', blocked: '受阻', done: '已完成',
    low: '低', medium: '中', high: '高', urgent: '紧急' },
  en: { todo: 'To do', in_progress: 'In progress', review: 'In review', blocked: 'Blocked', done: 'Done',
    low: 'Low', medium: 'Medium', high: 'High', urgent: 'Urgent' },
}

interface TasksPanelProps extends RoomPanelProps {
  members?: readonly Member[]
  humanHandle?: string
  onJump: (seq: number) => void
  onPreview: PreviewFile
}

function localInput(value?: string | null) {
  if (!value) return ''
  const date = new Date(value)
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function resolveDisplayAssignee(task: Task, members: readonly Member[], humanHandle: string) {
  if (task.assignee_id) {
    const m = members.find(item => item.conv_id === task.assignee_id)
    if (m) return '@' + m.handle
    if (task.assignee_id.toLowerCase() === humanHandle.toLowerCase()) return humanHandle
  }
  return task.assignee || null
}

function initialAssigneeValue(task: Task | undefined, members: readonly Member[], humanHandle: string) {
  if (!task) return ''
  if (task.assignee_id) {
    if (task.assignee_id.toLowerCase() === humanHandle.toLowerCase()) return 'human:' + humanHandle
    if (members.some(m => m.conv_id === task.assignee_id)) return 'member:' + task.assignee_id
  }
  if (!task.assignee) return ''
  if (task.assignee.toLowerCase() === humanHandle.toLowerCase()) return 'human:' + humanHandle
  const matched = members.find(m => m.handle.toLowerCase() === task.assignee!.replace(/^@/, '').toLowerCase())
  if (matched) return 'member:' + matched.conv_id
  return 'legacy:' + task.assignee
}

function taskToDraft(
  task: Task | undefined,
  initialStatus: TaskStatus,
  members: readonly Member[],
  humanHandle: string,
): TaskFormDraft {
  return {
    title: task?.title ?? '',
    description: task?.description ?? '',
    status: task?.status ?? initialStatus,
    priority: task?.priority ?? 'medium',
    assigneeSel: initialAssigneeValue(task, members, humanHandle),
    seq: task?.source_seq ? String(task.source_seq) : '',
    filePath: task?.file_path ?? '',
    due: localInput(task?.due_at),
    order: String(task?.sort_order ?? 0),
  }
}

function decodeAssignee(sel: string, members: readonly Member[], humanHandle: string) {
  if (sel.startsWith('human:')) return { assignee: humanHandle, assignee_id: humanHandle }
  if (sel.startsWith('member:')) {
    const id = sel.slice(7)
    const m = members.find(item => item.conv_id === id)
    return { assignee: m?.handle ?? id, assignee_id: id }
  }
  if (sel.startsWith('legacy:')) return { assignee: sel.slice(7), assignee_id: null }
  return { assignee: null, assignee_id: null }
}

function TaskEditor({ task, language, initialStatus, members, humanHandle, busy, conflictTask, save, cancel, onAcceptVersion }: {
  task?: Task; language: Language; initialStatus: TaskStatus
  members: readonly Member[]; humanHandle: string; busy: boolean
  conflictTask?: Task | null
  save: (body: TaskCreate | TaskPatch) => void; cancel: () => void
  onAcceptVersion?: (latest: Task) => void
}) {
  const zh = language === 'zh'
  const text = labels[language]
  const [baseDraft, setBaseDraft] = useState<TaskFormDraft>(() => taskToDraft(task, initialStatus, members, humanHandle))
  const [form, setForm] = useState<TaskFormDraft>(() => taskToDraft(task, initialStatus, members, humanHandle))
  const legacyValue = form.assigneeSel.startsWith('legacy:') ? form.assigneeSel.slice(7) : null

  function handleAcceptVersion(latest: Task) {
    const latestDraft = taskToDraft(latest, initialStatus, members, humanHandle)
    setForm(current => rebaseTaskDraft(current, baseDraft, latestDraft))
    setBaseDraft(latestDraft)
    onAcceptVersion?.(latest)
  }

  return <form className="task-column" onSubmit={event => {
    event.preventDefault()
    const { assignee, assignee_id } = decodeAssignee(form.assigneeSel, members, humanHandle)
    const dueIso = form.due
      ? (form.due === localInput(task?.due_at) ? (task?.due_at ?? null) : new Date(form.due).toISOString())
      : null
    if (!task) {
      save({
        title: form.title.trim(),
        description: form.description.trim(),
        status: form.status as TaskStatus,
        priority: form.priority as Priority,
        assignee,
        assignee_id,
        source_seq: Number(form.seq) || null,
        file_path: form.filePath.trim() || null,
        due_at: dueIso,
        sort_order: Number(form.order) || 0,
      })
      return
    }
    // Send only modified fields (plus version) so unrelated updates from other clients are never overwritten.
    const patch: TaskPatch = task.version ? { version: task.version } : {}
    if (form.title.trim() !== baseDraft.title.trim()) patch.title = form.title.trim()
    if (form.description.trim() !== baseDraft.description.trim()) patch.description = form.description.trim()
    if (form.status !== baseDraft.status) patch.status = form.status as TaskStatus
    if (form.priority !== baseDraft.priority) patch.priority = form.priority as Priority
    if (form.assigneeSel !== baseDraft.assigneeSel) {
      patch.assignee = assignee
      patch.assignee_id = assignee_id
    }
    if (form.seq !== baseDraft.seq) patch.source_seq = Number(form.seq) || null
    if (form.filePath.trim() !== baseDraft.filePath.trim()) patch.file_path = form.filePath.trim() || null
    if (form.due !== baseDraft.due) patch.due_at = dueIso
    if (form.order !== baseDraft.order) patch.sort_order = Number(form.order) || 0
    if (Object.keys(patch).every(k => k === 'version')) {
      patch.title = form.title.trim()
    }
    save(patch)
  }}>
    {conflictTask && <div className="board-item" role="alert" style={{ borderColor: 'var(--warning)' }}>
      <p style={{ color: 'var(--warning)' }}>
        {zh
          ? `保存冲突：该任务已被更新为「${text[conflictTask.status]}」，当前负责人：${resolveDisplayAssignee(conflictTask, members, humanHandle) ?? '未分配'}（v${conflictTask.version ?? 1}）。你的编辑草稿已保留。`
          : `Conflict: task is now "${text[conflictTask.status]}", owner: ${resolveDisplayAssignee(conflictTask, members, humanHandle) ?? 'Unassigned'} (v${conflictTask.version ?? 1}). Your draft was preserved.`}
      </p>
      <div className="file-list">
        {onAcceptVersion && <button type="button" onClick={() => handleAcceptVersion(conflictTask)}>
          {zh ? '同步最新状态并保留我的改动' : 'Merge latest status & keep my edits'}
        </button>}
        <button type="button" onClick={cancel}>{zh ? '放弃草稿' : 'Discard draft'}</button>
      </div>
    </div>}
    <label>{zh ? '标题' : 'Title'} <input required maxLength={256} value={form.title}
      onChange={e => setForm(f => ({ ...f, title: e.target.value }))} /></label>
    <label>{zh ? '描述' : 'Description'} <textarea value={form.description}
      onChange={e => setForm(f => ({ ...f, description: e.target.value }))} /></label>
    <div className="file-list">
      <label>{zh ? '状态' : 'Status'} <select value={form.status} onChange={e => setForm(f => ({ ...f, status: e.target.value }))}>
        {statuses.map(s => <option value={s} key={s}>{text[s]}</option>)}
      </select></label>
      <label>{zh ? '优先级' : 'Priority'} <select value={form.priority} onChange={e => setForm(f => ({ ...f, priority: e.target.value }))}>
        {priorities.map(p => <option key={p} value={p}>{text[p]}</option>)}
      </select></label>
      <label>{zh ? '负责人' : 'Assignee'} <select value={form.assigneeSel} onChange={e => setForm(f => ({ ...f, assigneeSel: e.target.value }))}>
        <option value="">{zh ? '未分配' : 'Unassigned'}</option>
        <option value={'human:' + humanHandle}>{humanHandle}</option>
        {members.map(m => <option key={m.conv_id} value={'member:' + m.conv_id}>@{m.handle}</option>)}
        {legacyValue && <option value={'legacy:' + legacyValue}>{legacyValue} ({zh ? '历史文本' : 'legacy'})</option>}
      </select></label>
      <label>{zh ? '关联消息 #' : 'Message #'} <input type="number" min={1} value={form.seq}
        onChange={e => setForm(f => ({ ...f, seq: e.target.value }))} /></label>
      <label>{zh ? '文件路径' : 'File path'} <input value={form.filePath}
        onChange={e => setForm(f => ({ ...f, filePath: e.target.value }))} /></label>
      <label>{zh ? '截止时间（本地）' : 'Due (local)'} <input type="datetime-local" value={form.due}
        onChange={e => setForm(f => ({ ...f, due: e.target.value }))} /></label>
      <label>{zh ? '排序' : 'Sort order'} <input type="number" value={form.order}
        onChange={e => setForm(f => ({ ...f, order: e.target.value }))} /></label>
    </div>
    <div className="file-list">
      <button className="primary" disabled={busy || !form.title.trim()}>{zh ? '保存任务' : 'Save task'}</button>
      <button type="button" disabled={busy} onClick={cancel}>{zh ? '取消' : 'Cancel'}</button>
    </div>
  </form>
}

export function TasksPanel(props: TasksPanelProps) {
  return <Tasks key={props.room.slug} {...props} />
}

function Tasks({ room, language, refreshKey, members = [], humanHandle = 'Human', onJump, onPreview }: TasksPanelProps) {
  const { slug } = room
  const zh = language === 'zh'
  const text = labels[language]
  const list = useRoomList(slug, api.tasks, refreshKey)
  const [filter, setFilter] = useState<TaskStatus | ''>('')
  const [kanban, setKanban] = useState(true)
  const [editing, setEditing] = useState<Task | 'new' | null>(null)
  const [conflictMsg, setConflictMsg] = useState<string | null>(null)
  const [conflictTask, setConflictTask] = useState<Task | null>(null)
  const tasks = list.items.filter(task => !filter || task.status === filter)
  const disabled = !!editing || list.busy
  function fileName(path: string) {
    return path.split(/[\\/]/).filter(Boolean).pop() || path
  }
  async function runTaskMutation(action: () => Promise<unknown>, onSuccess?: () => void) {
    setConflictMsg(null)
    setConflictTask(null)
    try {
      await action()
      onSuccess?.()
      await list.reload()
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        const latest = (error.detail as { task?: Task } | undefined)?.task ?? null
        setConflictTask(latest)
        const owner = latest ? (resolveDisplayAssignee(latest, members, humanHandle) ?? (zh ? '未分配' : 'Unassigned')) : null
        setConflictMsg(
          latest
            ? (zh
              ? `任务冲突：现负责人 ${owner} · 状态「${text[latest.status]}」（v${latest.version ?? 1}）`
              : `Task conflict: owner ${owner} · status "${text[latest.status]}" (v${latest.version ?? 1})`)
            : error.message,
        )
        await list.reload()
      } else {
        setConflictMsg(error instanceof Error ? error.message : (zh ? '操作失败' : 'Action failed'))
      }
    }
  }
  function card(task: Task) {
    const { id, priority, source_seq, file_path } = task
    const owner = resolveDisplayAssignee(task, members, humanHandle)
    const unassigned = !task.assignee && !task.assignee_id
    return <article key={id} className="task-card" data-priority={priority} style={{ display: 'grid', gap: 8 }}>
      <div className="task-card-head">
        <h3>{task.title}</h3>
        <small className={'priority-pill priority-' + priority}>
          {text[priority]}
        </small>
      </div>
      {task.description && <p style={{ whiteSpace: 'pre-wrap' }}>{task.description}</p>}
      <div className="toolbar">
        <small>{owner || (zh ? '未分配' : 'Unassigned')}</small>
        {task.due_at && <time dateTime={task.due_at}>{zh ? '截止 ' : 'Due '}{new Date(task.due_at).toLocaleString(language)}</time>}
      </div>
      {(source_seq || file_path) && <div className="file-list task-card-refs">
        {source_seq && <button type="button" onClick={() => onJump(source_seq)}>#{source_seq}</button>}
        {file_path && <button type="button" className="task-file-btn" title={file_path}
          onClick={() => onPreview(resolveRoomFilePath(room, file_path), null, null, fileName(file_path))}>
          📄 {fileName(file_path)}
        </button>}
      </div>}
      <div className="task-card-actions">
        <select disabled={disabled} aria-label={(zh ? '状态 ' : 'Status ') + task.title} value={task.status}
          onChange={e => {
            const status = e.target.value as TaskStatus
            void runTaskMutation(() => api.updateTask(slug, id, { status, version: task.version }))
          }}>
          {statuses.map(s => <option key={s} value={s}>{text[s]}</option>)}
        </select>
        <div className="task-card-btns">
          {unassigned && <button type="button" className="primary" disabled={disabled}
            onClick={() => void runTaskMutation(() => api.claimTask(slug, id, { version: task.version }))}>
            {zh ? '认领' : 'Claim'}
          </button>}
          <button type="button" disabled={disabled} onClick={() => {
            setConflictMsg(null); setConflictTask(null); setEditing(task)
          }}>{zh ? '编辑' : 'Edit'}</button>
          <button type="button" disabled={disabled} onClick={() => {
            if (window.confirm((zh ? '删除任务？' : 'Delete task? ') + task.title))
              void list.change(() => api.deleteTask(slug, id))
          }}>{zh ? '删除' : 'Delete'}</button>
        </div>
      </div>
    </article>
  }
  return <section style={{ display: 'grid', gap: 12 }}>
    <header className="toolbar">
      <h2>{t(language, 'tasks')} · {tasks.length}</h2>
      <button type="button" className="primary" disabled={disabled} onClick={() => {
        setConflictMsg(null); setConflictTask(null); setEditing('new')
      }}>
        {zh ? '新建任务' : 'New task'}
      </button>
    </header>
    <div className="toolbar">
      <div className="segmented">
        <button type="button" aria-pressed={kanban} onClick={() => setKanban(true)}>{zh ? '看板' : 'Board'}</button>
        <button type="button" aria-pressed={!kanban} onClick={() => setKanban(false)}>{zh ? '列表' : 'List'}</button>
      </div>
      <select aria-label={zh ? '按状态筛选' : 'Filter by status'} value={filter}
        onChange={e => setFilter(e.target.value as TaskStatus | '')}>
        <option value="">{zh ? '全部状态' : 'All statuses'}</option>
        {statuses.map(s => <option key={s} value={s}>{text[s]}</option>)}
      </select>
    </div>
    {conflictMsg && !editing && <div className="toolbar alert-banner" role="alert">
      <span>{conflictMsg}</span>
      <button type="button" aria-label={t(language, 'close')} onClick={() => setConflictMsg(null)}>✕</button>
    </div>}
    <PanelStatus language={language} {...list} />
    {editing && <TaskEditor task={editing === 'new' ? undefined : editing} language={language}
      initialStatus={filter || 'todo'} members={members} humanHandle={humanHandle} busy={list.busy}
      conflictTask={editing !== 'new' && conflictTask?.id === editing.id ? conflictTask : null}
      onAcceptVersion={latest => {
        setEditing(latest)
        setConflictTask(null)
        setConflictMsg(null)
      }}
      cancel={() => { setEditing(null); setConflictTask(null); setConflictMsg(null) }}
      save={body => void runTaskMutation(
        () => editing === 'new' ? api.createTask(slug, body as TaskCreate) : api.updateTask(slug, editing.id, body),
        () => { setEditing(null); setConflictTask(null); setConflictMsg(null) },
      )} />}
    {kanban ? <div className="kanban">
      {statuses.filter(s => !filter || s === filter).map(s => {
        const column = tasks.filter(task => task.status === s)
        return <section key={s} className="task-column">
          <h3>{text[s]} · {column.length}</h3>
          {column.map(card)}
        </section>
      })}
    </div> : tasks.length ? tasks.map(card) : !list.loading && <small>{zh ? '暂无任务' : 'No tasks'}</small>}
  </section>
}

export default TasksPanel
