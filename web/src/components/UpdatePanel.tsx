import { useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api.ts'
import type { Language } from '../i18n.ts'
import { createUpdatePoller } from '../liveHelpers.ts'
import type { Settings, SettingsUpdate, UpdateState, UpdateStatus } from '../types.ts'

function safeGithubUrl(url: string | null | undefined): string | null {
  if (!url) return null
  return /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+(?:\/[^\s]*)?$/.test(url) ? url : null
}

function formatTime(iso: string | null | undefined, language: Language): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function stateLabel(state: UpdateState, zh: boolean, needsBaseline: boolean): string {
  switch (state) {
    case 'checking': return zh ? '正在检查…' : 'Checking…'
    case 'up_to_date': return zh ? '已是最新' : 'Up to date'
    case 'available': return needsBaseline
      ? (zh ? '可同步最新版' : 'Ready to sync')
      : (zh ? '发现新版本' : 'Update available')
    case 'offline': return zh ? '网络离线' : 'Offline'
    case 'rate_limited': return zh ? '请求受限' : 'Rate limited'
    case 'updating': return zh ? '正在更新…' : 'Updating…'
    case 'restart_required': return zh ? '更新就绪 · 待重启' : 'Updated · Restart required'
    case 'restarting': return zh ? '正在重启服务…' : 'Restarting server…'
    case 'error': return zh ? '更新未完成' : 'Update failed'
    default: return zh ? '尚未检查' : 'Not checked'
  }
}

function stepLabel(step: string | null | undefined, zh: boolean): string {
  switch (step) {
    case 'preflight': return zh ? '检查本地环境与仓库状态' : 'Checking local repository state'
    case 'git_pull': return zh ? '从 GitHub 拉取最新代码' : 'Pulling latest commits from GitHub'
    case 'downloading': return zh ? '下载并校验 GitHub 更新包' : 'Downloading and verifying GitHub archive'
    case 'web_build': return zh ? '重新构建前端界面 (web/dist)' : 'Rebuilding Web UI bundle'
    case 'restarting': return zh ? '本地服务正在冷重启（约 3–6 秒）' : 'Local server cold restart (about 3–6 seconds)'
    case 'done': return zh ? '文件更新已完成' : 'Update files ready'
    default: return ''
  }
}

function friendlyError(status: UpdateStatus, zh: boolean): string | null {
  if (!status.error) return null
  if (status.error === 'dirty_worktree') {
    return zh
      ? '检测到本地未提交的代码改动，为避免覆盖你的修改已中止更新。请先提交或暂存下列文件：'
      : 'Local uncommitted changes detected. Commit or stash these files before updating:'
  }
  if (status.state === 'rate_limited') {
    const mins = status.retry_after ? Math.max(1, Math.ceil(status.retry_after / 60)) : 5
    return zh
      ? `GitHub API 触发临时限流，请约 ${mins} 分钟后再试。`
      : `GitHub API rate limit reached. Try again in about ${mins} min.`
  }
  if (status.state === 'offline') {
    return zh
      ? '暂时无法连接 GitHub，请检查网络或代理设置后重试。'
      : 'Unable to reach GitHub right now. Check your network or proxy settings.'
  }
  return status.error
}

export function UpdatePanel({
  language,
  settings,
  status: liveStatus,
  onStatus,
  onSaveSettings,
  onRestarting,
}: {
  language: Language
  settings: Settings
  status: UpdateStatus | null
  onStatus: (status: UpdateStatus) => void
  onSaveSettings: (patch: SettingsUpdate) => Promise<void>
  onRestarting: () => void
}) {
  const zh = language === 'zh'
  const [checking, setChecking] = useState(false)
  const [starting, setStarting] = useState(false)
  const [confirmApply, setConfirmApply] = useState(false)
  const [savingPref, setSavingPref] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const status = liveStatus
  const state = status?.state
  const canRestart = Boolean(status?.can_restart)
  const shouldPoll = state === 'updating' || state === 'restarting'
  const latest = useRef({ onStatus, onRestarting, state, canRestart })
  const restartNotified = useRef(false)

  useEffect(() => {
    latest.current = { onStatus, onRestarting, state, canRestart }
  }, [onStatus, onRestarting, state, canRestart])

  function notifyRestarting() {
    if (restartNotified.current) return
    restartNotified.current = true
    latest.current.onRestarting()
  }

  useEffect(() => {
    if (state === 'restarting') notifyRestarting()
    else if (state !== 'updating') restartNotified.current = false
  }, [state])

  useEffect(() => {
    if (!shouldPoll) return
    const poller = createUpdatePoller({
      fetchStatus: api.updateStatus,
      onStatus: next => latest.current.onStatus(next),
      onRestarting: notifyRestarting,
      get activeState() { return latest.current.state },
      get canRestart() { return latest.current.canRestart },
    })
    return () => poller.stop()
  }, [shouldPoll])

  useEffect(() => {
    if (liveStatus) return
    let active = true
    api.updateStatus().then(data => { if (active) onStatus(data) }).catch(() => {})
    return () => { active = false }
  }, [liveStatus, onStatus])

  const busy = checking || starting || shouldPoll
  const tone = status
    ? status.state === 'up_to_date'
      ? 'ok'
      : status.state === 'available' || status.state === 'updating' || status.state === 'restarting'
        ? 'accent'
        : status.state === 'error'
          ? 'danger'
          : 'warn'
    : 'muted'

  async function handleCheck() {
    setChecking(true)
    setNotice(null)
    try {
      onStatus(await api.checkUpdates(true))
    } catch (error) {
      setNotice(error instanceof Error ? error.message : (zh ? '检查更新失败' : 'Check failed'))
    } finally {
      setChecking(false)
    }
  }

  async function handleApply() {
    setStarting(true)
    setNotice(null)
    try {
      const next = await api.applyUpdate(Boolean(status?.can_restart))
      onStatus(next)
      if (next.state === 'restarting') notifyRestarting()
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        setNotice(zh ? '已有更新任务正在进行中。' : 'An update is already running.')
      } else {
        setNotice(error instanceof Error ? error.message : (zh ? '启动更新失败' : 'Could not start update'))
      }
    } finally {
      setStarting(false)
    }
  }

  async function handleRestart() {
    setStarting(true)
    setNotice(null)
    try {
      const res = await api.restartServer()
      if (res.restarting) {
        if (status) onStatus({ ...status, state: 'restarting', step: 'restarting', progress: 100, error: null })
        notifyRestarting()
      } else if (res.message) {
        setNotice(res.message)
      }
    } catch (error) {
      setNotice(error instanceof Error ? error.message : (zh ? '重启失败' : 'Restart failed'))
    } finally {
      setStarting(false)
    }
  }

  async function toggleAutoCheck(checked: boolean) {
    setSavingPref(true)
    setNotice(null)
    try {
      await onSaveSettings({ auto_check_updates: checked })
    } catch {
      setNotice(zh ? '保存设置失败' : 'Failed to save setting')
    } finally {
      setSavingPref(false)
    }
  }

  const ghLink = safeGithubUrl(status?.release_url)
  const errText = status ? friendlyError(status, zh) : null
  const primaryCanRun = Boolean(
    status && status.can_self_update && !busy && (
      status.update_available || status.needs_baseline || status.state === 'error'
    ),
  )

  return <div className="stack update-panel">
    <div className="update-card stack">
      <div className="toolbar">
        <div className="file-list">
          <strong>AgentDeck v{status?.current_version ?? '0.1.0'}</strong>
          {status?.current_commit_short && <code>{status.current_commit_short}</code>}
          {status && <span className="update-chip">{status.install_mode === 'git' ? 'Git' : 'ZIP'}</span>}
        </div>
        {status && <span className={'update-pill tone-' + tone}>
          {checking ? stateLabel('checking', zh, false) : stateLabel(status.state, zh, status.needs_baseline)}
        </span>}
      </div>

      {status && <table className="diagnostics update-meta"><tbody>
        <tr>
          <th>{zh ? '更新源' : 'Source'}</th>
          <td><code>{status.repo}@{status.branch}</code></td>
        </tr>
        <tr>
          <th>{zh ? '远端最新版本' : 'Latest remote'}</th>
          <td>
            {status.latest_commit_short ? <>
              <code>{status.latest_commit_short}</code>
              {status.latest_message && <> · {status.latest_message}</>}
              {ghLink && <> · <a href={ghLink} target="_blank" rel="noreferrer">{zh ? '查看改动' : 'View diff'}</a></>}
            </> : '—'}
          </td>
        </tr>
        <tr>
          <th>{zh ? '上次检查' : 'Last checked'}</th>
          <td>{formatTime(status.checked_at, language)}</td>
        </tr>
        <tr>
          <th>{zh ? '本机更新能力' : 'Local capabilities'}</th>
          <td>
            {status.install_mode === 'git' ? (zh ? 'Git 快进拉取' : 'Git fast-forward') : (zh ? 'GitHub 压缩包覆写' : 'GitHub ZIP overlay')}
            {' · '}
            {status.npm_available ? (zh ? '前端自动构建可用' : 'Web rebuild ready') : (zh ? '未检测到 npm（保留现有前端）' : 'npm missing (keeps current Web UI)')}
            {' · '}
            {status.can_restart ? (zh ? '支持自动重启' : 'Auto-restart ready') : (zh ? '需手动重启服务' : 'Manual restart required')}
          </td>
        </tr>
      </tbody></table>}

      <div className="toolbar">
        <button type="button" disabled={busy} onClick={handleCheck}>
          {checking ? (zh ? '检查中…' : 'Checking…') : (zh ? '检查更新' : 'Check for updates')}
        </button>
        {status?.state === 'restart_required' ? (
          status.can_restart
            ? <button type="button" className="primary" disabled={busy} onClick={handleRestart}>
                {zh ? '立即重启生效' : 'Restart now'}
              </button>
            : <small role="status">{zh ? '更新已写入，请手动重启本地服务后刷新页面。' : 'Update installed. Restart the server and reload.'}</small>
        ) : (
          <button type="button" className="primary" disabled={!primaryCanRun} onClick={() => setConfirmApply(true)}>
            {status?.state === 'updating'
              ? (zh ? '更新中…' : 'Updating…')
              : status?.state === 'restarting'
                ? (zh ? '正在重启…' : 'Restarting…')
                : status?.needs_baseline
                  ? (status.can_restart ? (zh ? '一键同步并重启' : 'Sync & restart') : (zh ? '一键同步最新版' : 'Sync latest'))
                  : (status?.can_restart ? (zh ? '一键更新并重启' : 'Update & restart') : (zh ? '一键更新' : 'Update now'))}
          </button>
        )}
      </div>

      {confirmApply && status && !busy && <div className="board-item confirm-box stack" role="status">
        <strong>{zh ? '本机程序更新确认' : 'Confirm local application update'}</strong>
        <small>{zh ? '操作者' : 'Operator'}: {zh ? '当前本地用户' : 'Local user'}</small>
        <small>
          {zh ? '变更范围' : 'Change scope'}: {status.install_mode === 'git' ? 'Git fast-forward' : 'GitHub ZIP overlay'}
          {' · '}<code>{status.repo}@{status.branch}</code>
          {' · '}{zh ? '更新程序代码与 web/dist（严格保留 data/、rooms/ 与认证凭证）' : 'updates source & web/dist only (preserves data/, rooms/, auth)'}
        </small>
        <div className="file-list">
          <button type="button" className="primary" onClick={() => { setConfirmApply(false); void handleApply() }}>
            {zh ? '确认更新' : 'Confirm update'}
          </button>
          <button type="button" onClick={() => setConfirmApply(false)}>{zh ? '取消' : 'Cancel'}</button>
        </div>
      </div>}

      {shouldPoll && status && <div className="stack update-progress">
        <div className="toolbar">
          <small role="status">{stepLabel(state === 'restarting' ? state : status.step, zh) || (zh ? '处理中…' : 'Working…')}</small>
          <small className="metric">{status.progress}%</small>
        </div>
        <progress value={status.progress} max={100} aria-label={zh ? '更新进度' : 'Update progress'} />
        {state === 'restarting' && <small>
          {zh ? '服务就绪后页面会自动刷新，无需手动刷新。' : 'This page will reload automatically when the server is ready. No manual refresh needed.'}
        </small>}
      </div>}

      {errText && <div className="stack">
        <p role="alert">{errText}</p>
        {!!status?.dirty_files.length && <pre className="code-block wrap">{status.dirty_files.join('\n')}</pre>}
      </div>}

      {notice && <p role="alert">{notice}</p>}

      {!!status?.logs.length && <details open={status.state === 'updating' || status.state === 'restarting' || status.state === 'error'}>
        <summary>{zh ? '更新日志' : 'Update logs'} ({status.logs.length})</summary>
        <pre className="code-block wrap update-logs">{status.logs.join('\n')}</pre>
      </details>}
    </div>

    <label>
      <input
        type="checkbox"
        checked={Boolean(settings.auto_check_updates)}
        disabled={savingPref}
        onChange={e => { void toggleAutoCheck(e.target.checked) }}
      />{' '}
      {zh ? '启动时自动检查 GitHub 新版本' : 'Automatically check GitHub for updates on startup'}
    </label>

    <small className="muted">
      {zh
        ? '安全保障：一键更新仅拉取官方仓库并严格保留你的 data/ 聊天记录、密码/Windows Hello 配置与 rooms/ 工作区文件；前端构建失败时自动回滚旧版界面。'
        : 'Safety guarantee: one-click updates preserve your data/ history, auth credentials, and rooms/ files, and roll back the previous Web UI if rebuilding fails.'}
    </small>
  </div>
}
