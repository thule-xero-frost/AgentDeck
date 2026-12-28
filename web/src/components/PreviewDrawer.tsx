import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import { parseCSV, parseDiff } from '../markdown.ts'
import type { FileContent, Message } from '../types.ts'
import { PanelStatus, useRoomList } from './BoardBar.tsx'
import { FileActions, MediaPreview, mediaKind, MessageItem, type MessageItemProps } from './MessageItem.tsx'
import { MessageMarkdown } from './MessageMarkdown.tsx'

type FileView = { mode: 'file'; path: string; line?: number | null; endLine?: number | null }
type PinsView = { mode: 'pinned'; refreshKey?: number } & Omit<MessageItemProps, 'message' | 'replyTo'>
export type PreviewDrawerProps = { language: Language; onClose: () => void } & (FileView | PinsView)

async function loadPins(slug: string) {
  const pins: Message[] = []
  let before: number | undefined
  for (;;) {
    const page = await api.messages(slug, { pinned_only: true, limit: 100, before })
    before = page[0]?.seq
    pins.push(...page.reverse())
    if (page.length < 100) return pins
  }
}

function PinnedMessages(props: PinsView) {
  const { slug, language, refreshKey, onJump, onPinChange } = props
  const list = useRoomList(slug, loadPins, refreshKey)
  return <>
    <PanelStatus language={language} {...list} />
    {!list.loading && !list.failed && !list.items.length &&
      <small>{language === 'zh' ? '暂无置顶消息' : 'No pinned messages'}</small>}
    {list.items.map(message => <div key={message.seq}>
      <button type="button" onClick={() => onJump(message.seq)}>
        {language === 'zh' ? '跳转到' : 'Jump to'} #{message.seq}
      </button>
      <MessageItem {...props} message={message} onPinChange={updated => {
        onPinChange?.(updated)
        void list.reload()
      }} />
    </div>)}
  </>
}

function TablePreview({ source, tsv, language }: { source: string; tsv: boolean; language: Language }) {
  const rows = useMemo(() => {
    try { return parseCSV(source, tsv ? '\t' : ',') }
    catch { return null }
  }, [source, tsv])
  if (!rows) return <>
    <small role="alert">{language === 'zh' ? '表格格式无效，显示原文' : 'Invalid table format. Showing source.'}</small>
    <pre>{source}</pre>
  </>
  if (!rows.length) return <small>{language === 'zh' ? '空表格' : 'Empty table'}</small>
  return <div className="table-wrap">
    <table style={{ whiteSpace: 'pre-wrap' }}>
      <thead><tr>{rows[0].map((value, i) => <th key={i} scope="col">{value}</th>)}</tr></thead>
      <tbody>{rows.slice(1).map((row, i) =>
        <tr key={i}>{row.map((value, j) => <td key={j}>{value}</td>)}</tr>)}</tbody>
    </table>
  </div>
}

function Source({ source, line, endLine }: Pick<FileView, 'line' | 'endLine'> & { source: string }) {
  const selected = useRef<HTMLElement>(null)
  useEffect(() => { selected.current?.scrollIntoView({ block: 'center' }) }, [source, line])
  if (!line) return <pre className="code-block" style={{ overflow: 'auto' }}><code>{source}</code></pre>
  const lines = source.split(/\r?\n/)
  return <pre><code>{lines.slice(0, line - 1).join('\n')}{line > 1 && '\n'}
    <mark ref={selected} style={{ background: 'var(--selection)', color: 'var(--text)' }}>
      {lines.slice(line - 1, endLine ?? line).join('\n')}
    </mark>{'\n'}{lines.slice(endLine ?? line).join('\n')}</code></pre>
}

// Keep scripts confined to an opaque origin and disable network subresources.
const previewPolicy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; font-src data:; media-src data: blob:; base-uri 'none'; form-action 'none'">`

function RenderFile({ file, language, line, endLine }: Pick<FileView, 'line' | 'endLine'> & {
  file: FileContent; language: Language
}) {
  const zh = language === 'zh'
  const source = file.content
  const extension = file.path.split('.').pop()?.toLowerCase()
  const markdown = ['md', 'markdown', 'mdx'].includes(extension ?? '')
  const embedded = ['html', 'htm', 'svg'].includes(extension ?? '')
  const diff = extension === 'diff' || extension === 'patch'
  const table = extension === 'csv' || extension === 'tsv'
  const [raw, setRaw] = useState(!!line)
  const words = useMemo(() => {
    if (!markdown) return 0
    const segmenter = new Intl.Segmenter(language, { granularity: 'word' })
    let count = 0
    for (const word of segmenter.segment(source)) if (word.isWordLike) count++
    return count
  }, [source, language, markdown])
  return <>
    {file.truncated && <p role="status" style={{ color: 'var(--warning)' }}>
      {zh ? '文件过长，仅显示部分内容' : 'Preview truncated'}
    </p>}
    {(markdown || embedded || diff || table) && <div className="toolbar" style={{ marginBottom: 12 }}>
      {markdown && <small>{words.toLocaleString(language)} {zh ? '词' : 'words'}</small>}
      <button type="button" aria-pressed={raw} onClick={() => setRaw(!raw)}>
        {raw ? t(language, 'preview') : zh ? '原文' : 'Raw'}
      </button>
    </div>}
    {raw ? <Source source={source} line={line} endLine={endLine} />
      : markdown ? <MessageMarkdown content={source} language={language} />
      : embedded ? <iframe sandbox="allow-scripts" title={file.path} referrerPolicy="no-referrer"
          style={{ width: '100%', height: '90%', border: 0, background: 'white' }}
          srcDoc={previewPolicy + source} />
      : table ? <TablePreview source={source} tsv={extension === 'tsv'} language={language} />
      : diff ? <div className="diff">{parseDiff(source).map((row, i) =>
          <div className="diff-line" data-kind={row.kind} key={i}>
            <small aria-hidden>{String(row.oldLine ?? '').padStart(4)} {String(row.newLine ?? '').padStart(4)}  </small>
            {row.text}
          </div>)}</div>
      : <Source source={source} />}
  </>
}

function FileBody(props: FileView & { language: Language }) {
  const { path, language } = props
  const [file, setFile] = useState<FileContent>()
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (mediaKind(path)) return
    let active = true
    setFailed(false)
    api.fileContent(path).then(
      value => { if (active) setFile(value) },
      () => { if (active) setFailed(true) },
    )
    return () => { active = false }
  }, [path, attempt])
  if (mediaKind(path)) return <MediaPreview path={path} language={language} />
  if (!file) return <PanelStatus language={language} failed={failed} loading={!failed} reload={() => setAttempt(attempt + 1)} />
  return <RenderFile {...props} file={file} />
}

export function PreviewDrawer(props: PreviewDrawerProps) {
  const { language, onClose } = props
  const fullTitle = props.mode === 'pinned' ? (language === 'zh' ? '置顶消息' : 'Pinned messages') : props.path
  const shortTitle = props.mode === 'pinned'
    ? fullTitle
    : (props.path.split(/[\\/]/).filter(Boolean).pop() || props.path)
  const key = props.mode === 'pinned' ? props.slug : JSON.stringify([props.path, props.line, props.endLine])
  return <aside className="preview-drawer" aria-label={fullTitle} onKeyDown={e => { if (e.key === 'Escape') onClose() }}>
    <header className="panel-header">
      <h3 title={fullTitle}>{shortTitle}</h3>
      <button type="button" onClick={onClose}>{t(language, 'close')}</button>
      {props.mode === 'file' && <FileActions key={key} path={props.path} language={language} line={props.line} />}
    </header>
    <div className="preview-body" key={key}>
      {props.mode === 'pinned' ? <PinnedMessages {...props} /> : <FileBody {...props} />}
    </div>
  </aside>
}

export default PreviewDrawer
