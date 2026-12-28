import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { Room, SearchResult } from '../types.ts'
import { Modal, type ModalProps } from './AuthModal.tsx'
import { PanelStatus, useRoomList } from './BoardBar.tsx'

interface SearchProps extends ModalProps {
  room: Room
  onJump: (slug: string, seq: number) => void
  onPreview: (path: string) => void
}

function Snippet({ content, query }: { content: string; query: string }) {
  const terms = query.match(/[\p{L}\p{N}_]+/gu)?.slice(0, 24)
  if (!terms?.length) return content.slice(0, 180)
  const pattern = new RegExp('(' + terms.join('|') + ')', 'iu')
  const start = Math.max(0, content.search(pattern) - 55)
  return <span>{start > 0 && '…'}
    {content.slice(start, start + 180).split(pattern).map((text, i) => i % 2 ? <mark key={i}>{text}</mark> : text)}
    {content.length > start + 180 && '…'}</span>
}

function Messages({ language, room, onJump }: SearchProps) {
  const zh = language === 'zh'
  const [all, setAll] = useState(false)
  const [query, setQuery] = useState('')
  const [sender, setSender] = useState('')
  const [results, setResults] = useState<SearchResult[]>([])
  const [offset, setOffset] = useState(0)
  const [more, setMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const q = query.trim()
  function reset() {
    setOffset(0)
    setResults([])
    setMore(false)
  }
  useEffect(() => {
    setFailed(false)
    setLoading(!!q)
    if (!q) return
    let active = true
    const timer = window.setTimeout(async () => {
      const page = { offset, limit: 100 }
      try {
        const data = await (all ? api.globalSearch(q, page) : api.search(room.slug, q, page))
        if (active) {
          setResults(previous => offset ? [...previous, ...data] : data)
          setMore(data.length === page.limit)
        }
      } catch { if (active) setFailed(true) }
      finally { if (active) setLoading(false) }
    }, offset ? 0 : 220)
    return () => { active = false; window.clearTimeout(timer) }
  }, [room.slug, q, all, offset, attempt])
  const handle = sender.trim().replace(/^@/, '').toLowerCase()
  const visible = results.filter(m => m.sender_handle.toLowerCase().includes(handle))
  return <>
    <div className="segmented">
      {[zh ? '当前房间' : 'Current room', zh ? '所有房间' : 'All rooms'].map((label, i) =>
        <button key={i} aria-pressed={all === !!i} onClick={() => {
          if (all !== !!i) { reset(); setAll(!!i) }
        }}>{label}</button>)}
    </div>
    <div className="fields">
      <input type="search" data-focus maxLength={4000} placeholder={t(language, 'messages') + ' · FTS5'}
        aria-label={t(language, 'messages')} value={query} onChange={e => {
          if (q !== e.target.value.trim()) reset()
          setQuery(e.target.value)
        }} />
      <input placeholder={zh ? '@发送者' : '@Sender'} aria-label={zh ? '发送者' : 'Sender'}
        value={sender} onChange={e => setSender(e.target.value)} />
    </div>
    {visible.map(m => <button className="result" key={m.seq} onClick={() => onJump(m.room_slug, m.seq)}>
      <small>#{m.room_name} · @{m.sender_handle} · {m.created_at.slice(0, 10)} · #{m.seq}</small>
      <Snippet content={m.content} query={q} />
    </button>)}
    <PanelStatus {...{ language, loading, failed }} reload={() => setAttempt(attempt + 1)} />
    {q && !loading && !failed && !visible.length && <small>{zh ? '未找到匹配消息' : 'No matches on loaded pages'}</small>}
    {more && !failed && <button disabled={loading} onClick={() => setOffset(offset + 100)}>
      {zh ? '加载更多' : 'Load more'}
    </button>}
  </>
}

function Files({ language, room, onPreview }: SearchProps) {
  const zh = language === 'zh'
  const [reports, setReports] = useState(false)
  const [query, setQuery] = useState('')
  const list = useRoomList(room.slug, reports ? api.reports : api.files)
  const root = room.collab_dir || 'rooms/' + room.slug
  const files = list.items.filter(f => f.path.toLowerCase().includes(query.trim().toLowerCase()))
  return <>
    <div className="segmented">
      <button aria-pressed={!reports} onClick={() => setReports(false)}>{t(language, 'files')}</button>
      <button aria-pressed={reports} onClick={() => setReports(true)}>{zh ? '报告' : 'Reports'}</button>
    </div>
    <input aria-label={t(language, 'files')} type="search" placeholder={zh ? '搜索路径' : 'Filter paths'}
      value={query} onChange={e => setQuery(e.target.value)} />
    <PanelStatus language={language} {...list} />
    {!list.loading && !list.failed && (!files.length ? <small>{zh ? '暂无文件' : 'No files'}</small> :
      files.map(f => <button className="result" key={f.path} onClick={() =>
        onPreview(root.replace(/[\\/]$/, '') + (reports ? '/reports/' : '/') + f.path)}>{f.path}</button>))}
  </>
}

function Calendar({ language, room, onJump }: SearchProps) {
  const list = useRoomList(room.slug, api.calendar)
  const [selected, setSelected] = useState('')
  const month = selected || (list.items.at(-1)?.date ?? new Date().toISOString()).slice(0, 7)
  const date = new Date(month + '-01T00:00:00Z')
  const year = date.getUTCFullYear()
  const index = date.getUTCMonth()
  const shift = (step: number) => new Date(Date.UTC(year, index + step, 1)).toISOString().slice(0, 7)
  const days = new Date(Date.UTC(year, index + 1, 0)).getUTCDate()
  const zh = language === 'zh'
  return <>
    <PanelStatus language={language} {...list} />
    <div className="toolbar">
      <button aria-label={zh ? '上个月' : 'Previous month'} onClick={() => setSelected(shift(-1))}>‹</button>
      <strong>{month} · UTC</strong>
      <button aria-label={zh ? '下个月' : 'Next month'} onClick={() => setSelected(shift(1))}>›</button>
    </div>
    <div className="calendar">
      {(zh ? [...'日一二三四五六'] : ['Su','Mo','Tu','We','Th','Fr','Sa']).map(d => <small key={d}>{d}</small>)}
      {Array.from({ length: days }, (_, i) => {
        const day = month + '-' + String(i + 1).padStart(2, '0')
        const active = list.items.find(entry => entry.date === day)
        return <button key={day} disabled={!active} style={{ gridColumnStart: !i ? date.getUTCDay() + 1 : undefined }}
          onClick={() => active && onJump(room.slug, active.first_seq)}>
          {i + 1}{active && <small>{active.count}</small>}
        </button>
      })}
    </div>
    <small>{zh ? '选择活跃日期跳至当天第一条消息。' : 'Select an active day to jump to its first message.'}</small>
  </>
}

export function SearchModal(props: SearchProps) {
  const { language, room, onClose } = props
  const [tab, setTab] = useState(0)
  const zh = language === 'zh'
  return <Modal wide {...{ language, onClose }} title={(zh ? '搜索' : 'Search') + ' · #' + room.name}>
    <div className="segmented">
      {[t(language, 'messages'), zh ? '文件与报告' : 'Files & reports', t(language, 'calendar')].map((label, i) =>
        <button key={i} aria-pressed={tab === i} onClick={() => setTab(i)}>{label}</button>)}
    </div>
    {tab === 0 ? <Messages {...props} /> : tab === 1 ? <Files {...props} /> : <Calendar {...props} />}
  </Modal>
}
