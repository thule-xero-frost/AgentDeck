import { useEffect, useRef, useState } from 'react'
import { api } from '../api.ts'
import { t } from '../i18n.ts'
import type { FileItem, Room, RoomScope } from '../types.ts'
import { PanelStatus, useRoomList, type RoomPanelProps } from './BoardBar.tsx'
import { FileActions, type PreviewFile } from './MessageItem.tsx'

interface WorkspaceFilesPanelProps extends RoomPanelProps {
  maxUploadBytes?: number
  onPreview: PreviewFile
  onAttach: (file: FileItem) => void
  onJump?: (seq: number) => void
}

type ScopeCategory = 'all' | 'shared' | 'artifacts' | 'referenced'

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

function Files({ room, language, refreshKey, maxUploadBytes, onPreview, onAttach, onJump }: WorkspaceFilesPanelProps) {
  const zh = language === 'zh'
  const list = useRoomList(room.slug, api.files, refreshKey)
  const [scope, setScope] = useState<RoomScope | null>(null)
  const [category, setCategory] = useState<ScopeCategory>('all')
  const [query, setQuery] = useState('')
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [uploaded, setUploaded] = useState<FileItem[]>([])
  const input = useRef<HTMLInputElement>(null)
  const limitBytes = maxUploadBytes ?? 25 * 1024 * 1024

  useEffect(() => {
    let active = true
    api.roomScope(room.slug).then(data => { if (active) setScope(data) }).catch(() => {})
    return () => { active = false }
  }, [room.slug, refreshKey, uploaded.length])

  const filter = query.trim().toLowerCase()
  const files = new Map<string, FileItem & { source?: 'shared' | 'artifact' }>()
  const uploadPaths = new Map(uploaded.map(file => [file.name, file.path]))
  if (scope) {
    for (const file of scope.categories.shared) files.set(file.path, { ...file, source: 'shared' })
    for (const file of scope.categories.artifacts) {
      if (!files.has(file.path)) files.set(file.path, { ...file, source: 'artifact' })
    }
  } else {
    for (const file of uploaded) files.set(file.path, { ...file, source: 'shared' })
    for (const file of list.items) {
      const absolute = !room.collab_dir && uploadPaths.get(file.name)
      files.set(absolute || workspacePath(room, file.path), { ...file, source: 'artifact' })
    }
  }
  const sharedCount = scope?.categories.shared.length ?? uploaded.length
  const artifactCount = scope?.categories.artifacts.length ?? list.items.length
  const referencedItems = (scope?.categories.referenced ?? []).filter(r =>
    !filter || r.path.toLowerCase().includes(filter) || r.name.toLowerCase().includes(filter))
  const visible = [...files].filter(([, file]) => {
    if (category === 'shared' && file.source !== 'shared') return false
    if (category === 'artifacts' && file.source !== 'artifact') return false
    if (category === 'referenced') return false
    const label = (file.original_name || file.name).toLowerCase()
    return !filter || file.path.toLowerCase().includes(filter) || label.includes(filter)
  })
  const showReferenced = category === 'all' || category === 'referenced'
  const totalCount = visible.length + (showReferenced ? referencedItems.length : 0)

  return <section style={{ display: 'grid', gap: 10 }}>
    <header className="toolbar">
      <h2>{t(language, 'files')} · {totalCount}</h2>
      <div className="file-list">
        <button type="button" disabled={list.busy || list.loading} onClick={() => {
          list.reload()
          api.roomScope(room.slug).then(setScope).catch(() => {})
        }}>{zh ? '刷新' : 'Refresh'}</button>
        <button type="button" className="primary" disabled={list.busy} onClick={() => input.current?.click()}>
          {list.busy ? (zh ? '上传中…' : 'Uploading…') : (zh ? '上传文件' : 'Upload file')}
        </button>
        <input type="file" hidden ref={input} onChange={e => {
          const file = e.target.files?.[0]
          e.target.value = ''
          setUploadError(null)
          if (!file) return
          if (file.size > limitBytes) {
            setUploadError(zh
              ? `文件「${file.name}」大小 ${size(file.size, language)} 超过上限（${size(limitBytes, language)}）。`
              : `File "${file.name}" (${size(file.size, language)}) exceeds the ${size(limitBytes, language)} limit.`)
            return
          }
          void list.change(async () => {
            const item = await api.upload(room.slug, file)
            setUploaded(previous => [item, ...previous])
            setQuery('')
          })
        }} />
      </div>
    </header>
    <div className="board-item scope-box">
      <strong>{zh ? '本房间授权访问范围' : 'Authorized room scope'}</strong>
      <small>{zh ? '房间协作目录' : 'Collaboration dir'}: <code>{scope?.collab_dir ?? workspacePath(room, '')}</code></small>
      {scope?.uploads_dir && scope.uploads_dir !== scope.collab_dir &&
        <small>{zh ? '主动上传目录' : 'Uploads dir'}: <code>{scope.uploads_dir}</code></small>}
      <small>
        {zh
          ? `单文件上传上限 ${size(limitBytes, language)} · 系统目录、敏感配置目录与符号链接默认禁止访问。`
          : `Upload limit: ${size(limitBytes, language)} per file · Sensitive/system folders and symlinks are blocked.`}
      </small>
    </div>
    {uploadError && <p role="alert" style={{ color: 'var(--danger)' }}>{uploadError}</p>}
    <div className="segmented" role="group" aria-label={zh ? '文件来源分类' : 'File sources'}>
      {([
        ['all', zh ? '全部' : 'All'],
        ['shared', `${zh ? '主动分享' : 'Shared'} (${sharedCount})`],
        ['artifacts', `${zh ? '房间产物' : 'Artifacts'} (${artifactCount})`],
        ['referenced', `${zh ? '消息引用' : 'Referenced'} (${scope?.categories.referenced.length ?? 0})`],
      ] as [ScopeCategory, string][]).map(([key, label]) =>
        <button key={key} type="button" aria-pressed={category === key} onClick={() => setCategory(key)}>{label}</button>)}
    </div>
    <input type="search" placeholder={zh ? '按文件名或路径搜索' : 'Search by name or path'}
      aria-label={zh ? '搜索文件' : 'Search files'} value={query} onChange={e => setQuery(e.target.value)} />
    <PanelStatus language={language} {...list} />
    {!list.loading && !list.failed && !totalCount &&
      <small>{filter ? (zh ? '无匹配文件' : 'No matches') : (zh ? '暂无文件' : 'No files yet')}</small>}
    {visible.map(([path, file]) => {
      const displayName = file.original_name || file.name
      return <article key={path} className="board-item" style={{ display: 'grid', gap: 6 }}>
        <div className="toolbar">
          <div className="file-list">
            <button type="button" className="file-chip" title={t(language, 'preview') + ' · ' + path}
              onClick={() => onPreview(path, null, null, displayName)}>{displayName}</button>
            <small className="badge">
              {file.source === 'shared' ? (zh ? '主动分享' : 'Shared') : (zh ? '房间产物' : 'Artifact')}
            </small>
          </div>
          <small className="metric">{size(file.size, language)}</small>
        </div>
        {file.path !== displayName && <small>{file.path}</small>}
        <div className="file-list">
          <button type="button" onClick={() => onAttach({ ...file, path })}>{zh ? '附加到聊天' : 'Attach to chat'}</button>
          <details>
            <summary style={{ cursor: 'pointer' }}>{zh ? '文件操作' : 'File actions'}</summary>
            <FileActions language={language} path={path} />
          </details>
        </div>
      </article>
    })}
    {showReferenced && referencedItems.map(ref => <article key={'ref:' + ref.path} className="board-item" style={{ display: 'grid', gap: 6 }}>
      <div className="toolbar">
        <div className="file-list">
          <button type="button" className="file-chip" title={ref.path}
            onClick={() => onPreview(ref.path, null, null, ref.name)}>{ref.name}</button>
          <small className="badge">{zh ? '消息引用' : 'Referenced'}</small>
          {!ref.exists && <small style={{ color: 'var(--warning)' }}>{zh ? '未找到' : 'Missing'}</small>}
        </div>
        {onJump && <button type="button" onClick={() => onJump(ref.message_seq)}>#{ref.message_seq}</button>}
      </div>
      <small>{ref.path}</small>
    </article>)}
  </section>
}

export default WorkspaceFilesPanel
