import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { BoardItem, Room } from '../types.ts'

export interface RoomPanelProps {
  room: Room
  language: Language
  /** Increment on a matching room event to reload a mounted panel. */
  refreshKey?: number
}

// Panels are keyed by room. Ignore late reads when a newer request has started.
export function useRoomList<T>(slug: string, load: (slug: string) => Promise<T[]>, refreshKey = 0) {
  const [items, setItems] = useState<T[]>([])
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const request = useRef(0)
  const reload = useCallback(async () => {
    const id = ++request.current
    setLoading(true)
    setFailed(false)
    try {
      const list = await load(slug)
      if (request.current === id) setItems(list)
    } catch {
      if (request.current === id) setFailed(true)
    } finally {
      if (request.current === id) setLoading(false)
    }
  }, [load, slug])
  useEffect(() => {
    void reload()
    return () => { ++request.current }
  }, [reload, refreshKey])
  async function change(action: () => Promise<unknown>, success?: () => void) {
    setBusy(true)
    setFailed(false)
    try {
      await action()
      success?.()
      await reload()
    } catch {
      setFailed(true)
    } finally {
      setBusy(false)
    }
  }
  return { items, loading, busy, failed, reload, change }
}

export function PanelStatus({ language, loading, failed, reload }: {
  language: Language; loading: boolean; failed: boolean; reload: () => void
}) {
  if (failed) return <div role="alert" className="toolbar" style={{ color: 'var(--danger)' }}>
    {language === 'zh' ? '操作失败，请检查输入和连接' : 'Action failed. Check your input and connection.'}
    <button type="button" onClick={reload}>{t(language, 'retry')}</button>
  </div>
  return loading ? <small role="status">{language === 'zh' ? '加载中…' : 'Loading…'}</small> : null
}

export function BoardBar(props: RoomPanelProps) {
  return <Board key={props.room.slug} {...props} />
}

function Board({ room, language, refreshKey }: RoomPanelProps) {
  const zh = language === 'zh'
  const { slug, board_max_chars: limit } = room
  const list = useRoomList(slug, api.board, refreshKey)
  const [editing, setEditing] = useState<BoardItem | 'new' | null>(null)
  const [all, setAll] = useState(false)
  const [content, setContent] = useState('')
  const [key, setKey] = useState('')
  const [label, setLabel] = useState('')
  const [pinned, setPinned] = useState(true)
  const used = Array.from(content).length
  const item = editing === 'new' ? null : editing
  const duplicate = !item && list.items.some(entry => entry.item_key === key.trim())
  const invalid = !key.trim() || /^\.{1,2}$|[/\\]/.test(key.trim()) || duplicate
  function edit(entry?: BoardItem) {
    setEditing(entry ?? 'new')
    setKey(entry?.item_key ?? '')
    setLabel(entry?.label ?? '')
    setContent(entry?.content ?? '')
    setPinned(entry?.pinned ?? true)
  }
  function save() {
    void list.change(() => api.putBoard(slug, key.trim(), {
      content, label: label.trim() || null, pinned,
      value: item && item.value === item.content ? content : item?.value,
      icon: item?.icon, sort_order: item?.sort_order,
    }), () => {
      setEditing(null)
      if (!pinned) setAll(true)
    })
  }
  return <section aria-label={t(language, 'board')} style={{ display: 'grid', gap: 8 }}>
    <div className="toolbar">
      <strong>{t(language, 'board')} · {list.items.length}</strong>
      <div className="file-list">
        <button type="button" aria-pressed={all} onClick={() => setAll(!all)}>
          {all ? (zh ? '仅置顶' : 'Pinned only') : (zh ? '显示全部' : 'Show all')}
        </button>
        <button type="button" disabled={!!editing || list.busy} onClick={() => edit()}>{zh ? '添加' : 'Add'}</button>
      </div>
    </div>
    <PanelStatus language={language} {...list} />
    <div className="file-list">
      {list.items.filter(entry => all || entry.pinned).map(entry =>
        <div key={entry.id} className="board-item">
          <div className="toolbar">
            <strong>{entry.pinned && '📌 '}{entry.icon} {entry.label || entry.item_key}</strong>
            <small className="metric">{Array.from(entry.content).length}/{limit}</small>
          </div>
          <p style={{ whiteSpace: 'pre-wrap' }}>{entry.content}</p>
          {entry.item_key && <div className="file-list">
            <button type="button" disabled={list.busy || !!editing} onClick={() => edit(entry)}>{zh ? '编辑' : 'Edit'}</button>
            <button type="button" disabled={list.busy || !!editing} onClick={() => {
              if (window.confirm((zh ? '删除公告？' : 'Delete entry? ') + entry.item_key))
                void list.change(() => api.deleteBoard(slug, entry.item_key!))
            }}>{zh ? '删除' : 'Delete'}</button>
          </div>}
        </div>)}
    </div>
    {editing && <form className="board-item" onSubmit={e => { e.preventDefault(); save() }}>
      <div className="file-list">
        <label>{zh ? '标识' : 'Key'} <input required maxLength={256} disabled={!!item} value={key}
          onChange={e => setKey(e.target.value)} aria-invalid={invalid} /></label>
        <label>{zh ? '标题' : 'Label'} <input value={label} onChange={e => setLabel(e.target.value)} /></label>
        <label><input type="checkbox" checked={pinned} onChange={e => setPinned(e.target.checked)} /> {t(language, 'pin')}</label>
      </div>
      {duplicate && <small role="alert">{zh ? '标识已存在' : 'Key already exists'}</small>}
      <textarea required aria-label={zh ? '公告内容' : 'Entry content'} value={content} onChange={e => setContent(e.target.value)} />
      <div className="toolbar">
        <small className="metric" style={{ color: used > limit ? 'var(--danger)' : undefined }}>{used}/{limit}</small>
        <button type="button" disabled={list.busy} onClick={() => setEditing(null)}>{zh ? '取消' : 'Cancel'}</button>
        <button className="primary" disabled={invalid || !content.trim() || used > limit || list.busy || list.loading || list.failed}>
          {zh ? '保存' : 'Save'}
        </button>
      </div>
    </form>}
  </section>
}

export default BoardBar
