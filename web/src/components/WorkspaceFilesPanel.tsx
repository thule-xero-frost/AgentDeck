import { useRef, useState } from 'react'
import { api } from '../api.ts'
import { t } from '../i18n.ts'
import type { FileItem, Room } from '../types.ts'
import { PanelStatus, useRoomList, type RoomPanelProps } from './BoardBar.tsx'
import { FileActions, type PreviewFile } from './MessageItem.tsx'

interface WorkspaceFilesPanelProps extends RoomPanelProps {
  onPreview: PreviewFile
  onAttach: (file: FileItem) => void
}

function workspacePath(room: Room, relative: string) {
  if (/^(?:[a-z]:[\\/]|[\\/])/i.test(relative)) return relative
  const root = room.collab_dir || 'rooms\\' + room.slug
  const separator = root.startsWith('/') ? '/' : '\\'
  return root.replace(/[\\/]+$/, '') + separator + relative.replace(/[\\/]/g, separator)
}

function size(bytes: number, locale: string) {
  const unit = Math.min(3, Math.floor(Math.log2(Math.max(1, bytes)) / 10))
  return (bytes / 1024 ** unit).toLocaleString(locale, { maximumFractionDigits: 1 }) +
    ' ' + ['B', 'KiB', 'MiB', 'GiB'][unit]
}

export function WorkspaceFilesPanel(props: WorkspaceFilesPanelProps) {
  return <Files key={props.room.slug} {...props} />
}

function Files({ room, language, refreshKey, onPreview, onAttach }: WorkspaceFilesPanelProps) {
  const zh = language === 'zh'
  const list = useRoomList(room.slug, api.files, refreshKey)
  const [query, setQuery] = useState('')
  const [uploaded, setUploaded] = useState<FileItem[]>([])
  const input = useRef<HTMLInputElement>(null)
  const filter = query.trim().toLowerCase()
  const files = new Map<string, FileItem>()
  // The listing is recursive and relative. Upload responses are absolute and
  // may live outside the room's custom collaboration directory.
  const uploadPaths = new Map(uploaded.map(file => [file.name, file.path]))
  for (const file of uploaded) files.set(file.path, file)
  for (const file of list.items) {
    const absolute = !room.collab_dir && uploadPaths.get(file.name)
    files.set(absolute || workspacePath(room, file.path), file)
  }
  const visible = [...files].filter(([, file]) => file.path.toLowerCase().includes(filter))
  return <section style={{ display: 'grid', gap: 10 }}>
    <header className="toolbar">
      <h2>{t(language, 'files')} · {visible.length}</h2>
      <div className="file-list">
        <button type="button" disabled={list.busy || list.loading} onClick={list.reload}>{zh ? '刷新' : 'Refresh'}</button>
        <button type="button" className="primary" disabled={list.busy} onClick={() => input.current?.click()}>
          {list.busy ? (zh ? '上传中…' : 'Uploading…') : (zh ? '上传文件' : 'Upload file')}
        </button>
        <input type="file" hidden ref={input} onChange={e => {
          const file = e.target.files?.[0]
          e.target.value = ''
          if (file) void list.change(async () => {
            const item = await api.upload(room.slug, file)
            setUploaded(previous => [item, ...previous])
            setQuery('')
          })
        }} />
      </div>
    </header>
    <small>{workspacePath(room, '')}</small>
    <input type="search" placeholder={zh ? '按文件名或路径搜索' : 'Search by name or path'}
      aria-label={zh ? '搜索文件' : 'Search files'} value={query} onChange={e => setQuery(e.target.value)} />
    <PanelStatus language={language} {...list} />
    {!list.loading && !list.failed && !visible.length &&
      <small>{filter ? (zh ? '无匹配文件' : 'No matches') : (zh ? '暂无文件' : 'No files yet')}</small>}
    {visible.map(([path, file]) => <article key={path} className="board-item" style={{ display: 'grid', gap: 6 }}>
      <div className="toolbar">
        <button type="button" className="file-chip" title={t(language, 'preview') + ' · ' + path}
          onClick={() => onPreview(path)}>{file.name}</button>
        <small className="metric">{size(file.size, language)}</small>
      </div>
      {file.path !== file.name && <small>{file.path}</small>}
      <div className="file-list">
        <button type="button" onClick={() => onAttach({ ...file, path })}>{zh ? '附加到聊天' : 'Attach to chat'}</button>
        <details>
          <summary style={{ cursor: 'pointer' }}>{zh ? '文件操作' : 'File actions'}</summary>
          <FileActions language={language} path={path} />
        </details>
      </div>
    </article>)}
  </section>
}

export default WorkspaceFilesPanel
