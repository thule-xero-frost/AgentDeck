import { useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { Priority, Task, TaskCreate, TaskStatus } from '../types.ts'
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
  onJump: (seq: number) => void
  onPreview: PreviewFile
}

function localInput(value?: string | null) {
  if (!value) return ''
  const date = new Date(value)
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function TaskEditor({ task, language, initialStatus, busy, save, cancel }: {
  task?: Task; language: Language; initialStatus: TaskStatus; busy: boolean
  save: (body: TaskCreate) => void; cancel: () => void
}) {
  const zh = language === 'zh'
  const text = labels[language]
  const [title, setTitle] = useState(task?.title ?? '')
  return <form className="task-column" onSubmit={event => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const value = (name: string) => String(form.get(name) ?? '').trim()
    const due = value('due')
    save({
      title: title.trim(), description: value('description'), status: value('status') as TaskStatus,
      priority: value('priority') as Priority, assignee: value('assignee') || null,
      source_seq: Number(value('seq')) || null, file_path: value('path') || null,
      due_at: due ? (due === localInput(task?.due_at) ? task?.due_at : new Date(due).toISOString()) : null,
      sort_order: Number(value('order')),
    })
  }}>
    <label>{zh ? '标题' : 'Title'} <input required maxLength={256} value={title}
      onChange={e => setTitle(e.target.value)} /></label>
    <label>{zh ? '描述' : 'Description'} <textarea name="description" defaultValue={task?.description} /></label>
    <div className="file-list">
      <label>{zh ? '状态' : 'Status'} <select name="status" defaultValue={task?.status ?? initialStatus}>
        {statuses.map(s => <option value={s} key={s}>{text[s]}</option>)}
      </select></label>
      <label>{zh ? '优先级' : 'Priority'} <select name="priority" defaultValue={task?.priority ?? 'medium'}>
        {priorities.map(p => <option key={p} value={p}>{text[p]}</option>)}
      </select></label>
      <label>{zh ? '负责人' : 'Assignee'} <input name="assignee" maxLength={256} defaultValue={task?.assignee ?? ''} /></label>
      <label>{zh ? '关联消息 #' : 'Message #'} <input name="seq" type="number" min={1}
        defaultValue={task?.source_seq ?? ''} /></label>
      <label>{zh ? '文件路径' : 'File path'} <input name="path" defaultValue={task?.file_path ?? ''} /></label>
      <label>{zh ? '截止时间（本地）' : 'Due (local)'} <input name="due" type="datetime-local"
        defaultValue={localInput(task?.due_at)} /></label>
      <label>{zh ? '排序' : 'Sort order'} <input name="order" type="number" defaultValue={task?.sort_order ?? 0} /></label>
    </div>
    <div className="file-list">
      <button className="primary" disabled={busy || !title.trim()}>{zh ? '保存任务' : 'Save task'}</button>
      <button type="button" disabled={busy} onClick={cancel}>{zh ? '取消' : 'Cancel'}</button>
    </div>
  </form>
}

export function TasksPanel(props: TasksPanelProps) {
  return <Tasks key={props.room.slug} {...props} />
}

function Tasks({ room: { slug }, language, refreshKey, onJump, onPreview }: TasksPanelProps) {
  const zh = language === 'zh'
  const text = labels[language]
  const list = useRoomList(slug, api.tasks, refreshKey)
  const [filter, setFilter] = useState<TaskStatus | ''>('')
  const [kanban, setKanban] = useState(true)
  const [editing, setEditing] = useState<Task | 'new' | null>(null)
  const tasks = list.items.filter(task => !filter || task.status === filter)
  const disabled = !!editing || list.busy
  function fileName(path: string) {
    return path.split(/[\\/]/).filter(Boolean).pop() || path
  }
  function card(task: Task) {
    const { id, priority, source_seq, file_path } = task
    return <article key={id} className="task-card" data-priority={priority} style={{ display: 'grid', gap: 8 }}>
      <div className="task-card-head">
        <h3>{task.title}</h3>
        <small className={'priority-pill priority-' + priority}>
          {text[priority]}
        </small>
      </div>
      {task.description && <p style={{ whiteSpace: 'pre-wrap' }}>{task.description}</p>}
      <div className="toolbar">
        <small>{task.assignee || (zh ? '未分配' : 'Unassigned')}</small>
        {task.due_at && <time dateTime={task.due_at}>{zh ? '截止 ' : 'Due '}{new Date(task.due_at).toLocaleString(language)}</time>}
      </div>
      {(source_seq || file_path) && <div className="file-list task-card-refs">
        {source_seq && <button type="button" onClick={() => onJump(source_seq)}>#{source_seq}</button>}
        {file_path && <button type="button" className="task-file-btn" title={file_path} onClick={() => onPreview(file_path)}>
          📄 {fileName(file_path)}
        </button>}
      </div>}
      <div className="task-card-actions">
        <select disabled={disabled} aria-label={(zh ? '状态 ' : 'Status ') + task.title} value={task.status}
          onChange={e => {
            const status = e.target.value as TaskStatus
            void list.change(() => api.updateTask(slug, id, { status }))
          }}>
          {statuses.map(s => <option key={s} value={s}>{text[s]}</option>)}
        </select>
        <div className="task-card-btns">
          <button type="button" disabled={disabled} onClick={() => setEditing(task)}>{zh ? '编辑' : 'Edit'}</button>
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
      <button type="button" className="primary" disabled={disabled} onClick={() => setEditing('new')}>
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
    <PanelStatus language={language} {...list} />
    {editing && <TaskEditor task={editing === 'new' ? undefined : editing} language={language}
      initialStatus={filter || 'todo'} busy={list.busy} cancel={() => setEditing(null)}
      save={body => list.change(() => editing === 'new' ? api.createTask(slug, body) : api.updateTask(slug, editing.id, body),
        () => setEditing(null))} />}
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
