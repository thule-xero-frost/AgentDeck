import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { FileRequest, Message } from '../types.ts'
import { MessageMarkdown } from './MessageMarkdown.tsx'

export type PreviewFile = (path: string, line?: number | null, endLine?: number | null) => void

export function FileActions({ language, path, line }: FileRequest & { language: Language }) {
  const zh = language === 'zh'
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<'copied' | 'failed' | null>(null)
  const commands = { open: api.open, openWith: api.openWith, ide: api.openIde, reveal: api.reveal }
  async function run(action: keyof typeof commands | 'copy') {
    setBusy(true)
    setResult(null)
    try {
      if (action === 'copy') {
        await navigator.clipboard.writeText(path)
        setResult('copied')
      } else if (!(await commands[action]({ path, line })).ok) setResult('failed')
    } catch {
      setResult('failed')
    } finally {
      setBusy(false)
    }
  }
  return <div className="file-list">
    <button type="button" disabled={busy} onClick={() => run('copy')}>{zh ? '复制路径' : 'Copy path'}</button>
    {(['open', 'openWith', 'ide', 'reveal'] as const).map(action =>
      <button type="button" key={action} disabled={busy} onClick={() => run(action)}>{t(language, action)}</button>)}
    {result && <small role="status">{result === 'copied' ? (zh ? '已复制' : 'Copied')
      : (zh ? '操作失败，请检查路径或权限' : 'Action failed. Check the path or permissions.')}</small>}
  </div>
}

export function mediaKind(path: string) {
  if (/\.(png|jpe?g|gif|webp|bmp|avif)$/i.test(path)) return 'image'
  if (/\.(mp4|webm|mov|mkv|avi)$/i.test(path)) return 'video'
  if (/\.(mp3|wav|ogg|m4a|flac|aac)$/i.test(path)) return 'audio'
  return null
}

export function MediaPreview({ path, language }: { path: string; language: Language }) {
  const [failed, setFailed] = useState(false)
  if (failed) return <small role="status">{language === 'zh' ? '无法加载媒体' : 'Media unavailable'}</small>
  const props = { src: api.rawUrl(path), onError: () => setFailed(true) }
  switch (mediaKind(path)) {
    case 'image': return <img {...props} alt={path} loading="lazy" style={{ borderRadius: 8 }} />
    case 'video': return <video {...props} aria-label={path} controls preload="metadata" />
    case 'audio': return <audio {...props} aria-label={path} controls preload="metadata" />
    default: return null
  }
}

export interface MessageItemProps {
  slug: string
  language: Language
  message: Message
  replyTo?: Message
  onJump: (seq: number) => void
  onReply: (message: Message) => void
  onPreview: PreviewFile
  onPinChange?: (message: Message) => void
}

function Quote({ slug, language, message, replyTo, onJump }: MessageItemProps) {
  const seq = message.reply_to_seq!
  const [loaded, setLoaded] = useState<Message>()
  const quote = replyTo?.seq === seq ? replyTo : loaded
  useEffect(() => {
    if (replyTo?.seq === seq) return
    let active = true
    api.messageRange(slug, seq, seq).then(([value]) => {
      if (active) setLoaded(value)
    }).catch(() => { /* Keep the sequence link for unavailable history. */ })
    return () => { active = false }
  }, [slug, seq, replyTo?.seq])
  return <button type="button" className="reply" onClick={() => onJump(seq)}>
    #{seq} · {quote && !quote.deleted_at
      ? quote.sender_handle + ' · ' + (quote.content || quote.media_items[0]?.path || '').slice(0, 120)
      : language === 'zh' ? '查看原消息' : 'View original'}
  </button>
}

function agentColor(handle: string) {
  let hash = 0
  for (const char of handle) hash = (hash * 31 + char.charCodeAt(0)) >>> 0
  return ['var(--accent)', 'var(--success)', 'var(--warning)', 'var(--danger)'][hash % 4]
}

export function MessageItem(props: MessageItemProps) {
  const { slug, language, message: m, onReply, onPreview, onPinChange } = props
  const zh = language === 'zh'
  const human = m.sender_role === 'human'
  const color = human ? 'var(--success)' : agentColor(m.sender_handle)
  const [pinned, setPinned] = useState(m.pinned)
  const [pinState, setPinState] = useState<'busy' | 'failed' | null>(null)
  useEffect(() => { setPinned(m.pinned) }, [m.pinned, m.seq, slug])
  async function togglePin() {
    setPinState('busy')
    try {
      const updated = await api.pin(slug, m.seq, !pinned)
      setPinned(updated.pinned)
      setPinState(null)
      onPinChange?.(updated)
    } catch {
      setPinState('failed')
    }
  }
  const receipts = zh ? { pending: '待送达', delivered: '已送达', acked: '已确认' }
    : { pending: 'Pending', delivered: 'Delivered', acked: 'Acknowledged' }
  const attachments = [...m.file_refs, ...m.media_items.filter(item => !m.file_refs.some(ref => ref.path === item.path))
    .map(item => ({ path: item.path, start_line: null, end_line: null }))]
  return <article className="message" data-role={m.sender_role} data-seq={m.seq}>
    {!human && <strong className="avatar" aria-hidden style={{ display: 'grid', placeItems: 'center', color }}>
      {m.sender_handle.slice(0, 1).toUpperCase()}
    </strong>}
    <div style={{ maxWidth: '100%' }}>
      <header className="message-meta">
        {human ? <>
          <strong>{m.sender_handle}</strong>
          <span title={zh ? '已验证的人类用户' : 'Verified human'} style={{ color }}>🛡 VERIFIED_HUMAN</span>
        </> : <strong style={{ color }}>@{m.sender_handle}</strong>}
        <span>#{m.seq}</span>
        <time dateTime={m.created_at} title={new Date(m.created_at).toLocaleString(language)}>
          {new Date(m.created_at).toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit' })}
        </time>
        {m.edited_at && <small>{zh ? '已编辑' : 'Edited'}</small>}
        {!m.deleted_at && <>
          <button type="button" onClick={() => onReply(m)}>{t(language, 'reply')}</button>
          <button type="button" aria-pressed={pinned} disabled={pinState === 'busy'} onClick={togglePin}>
            {pinned ? (zh ? '取消置顶' : 'Unpin') : t(language, 'pin')}
          </button>
          {pinState === 'failed' && <small role="alert">{zh ? '置顶操作失败' : 'Could not update pin'}</small>}
        </>}
      </header>
      {m.deleted_at ? <small>{zh ? '消息已删除' : 'Message deleted'}</small> : <>
        <div className="bubble">
          {m.reply_to_seq && <Quote key={slug + ':' + m.reply_to_seq} {...props} />}
          {m.content && !(m.content === '[media]' && m.media_items.length) &&
            <MessageMarkdown content={m.content} language={language} />}
          {!!attachments.length && <div style={{ display: 'grid', gap: 8, marginTop: 6,
            gridTemplateColumns: 'repeat(auto-fit,minmax(min(210px,100%),1fr))' }}>
            {attachments.map(({ path, start_line, end_line }, i) =>
              <div key={path + i}>
                {mediaKind(path) && <MediaPreview path={path} language={language} />}
                <div className="file-chip" title={path}>
                  <button type="button" className="name" onClick={() => onPreview(path, start_line, end_line)}>
                    {t(language, 'preview')} · {path.split(/[\\/]/).pop()}
                    {start_line && ' #L' + start_line + (end_line ? '–' + end_line : '')}
                  </button>
                </div>
                <details>
                  <summary style={{ cursor: 'pointer' }}>{zh ? '文件操作' : 'File actions'}</summary>
                  <FileActions language={language} path={path} line={start_line} />
                </details>
              </div>)}
          </div>}
        </div>
        {!!m.acks?.length && <footer className="file-list" style={{ marginTop: 6 }}>
          {m.acks.map(ack => <small className="file-chip" key={ack.conv_id}
            style={{ color: ack.status === 'acked' ? 'var(--success)' : undefined }}>
            {ack.target_handle ? '@' + ack.target_handle : ack.conv_id} · {receipts[ack.status]}
          </small>)}
        </footer>}
      </>}
    </div>
  </article>
}

export default MessageItem
