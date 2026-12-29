import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { Doctor, HookStatus, McpConfig, Settings, SettingsUpdate, UpdateStatus } from '../types.ts'
import { Modal, type ModalProps } from './AuthModal.tsx'
import { CopyButton } from './InviteAgentModal.tsx'
import { PanelStatus } from './BoardBar.tsx'
import { UpdatePanel } from './UpdatePanel.tsx'

function Diagnostics({ language }: { language: Language }) {
  const zh = language === 'zh'
  const [doctor, setDoctor] = useState<Doctor>()
  const [hooks, setHooks] = useState<HookStatus>()
  const [failed, setFailed] = useState(false)
  const [loading, setLoading] = useState(true)
  const [attempt, setAttempt] = useState(0)
  const [pendingHook, setPendingHook] = useState<{ target: 'antigravity' | 'claude'; action: 'install' | 'uninstall'; path: string } | null>(null)
  const reload = () => setAttempt(n => n + 1)
  useEffect(() => {
    let active = true
    setLoading(true)
    setFailed(false)
    Promise.all([api.doctor().then(data => { if (active) setDoctor(data) }),
      api.hookStatus().then(data => { if (active) setHooks(data) })])
      .catch(() => { if (active) setFailed(true) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [attempt])
  const check = (ok: boolean) => <span style={{ color: ok ? 'var(--success)' : 'var(--warning)' }}>
    {ok ? (zh ? '可用' : 'Ready') : (zh ? '未检测到' : 'Missing')}
  </span>
  return <>
    <div className="toolbar"><h3>Agent Doctor</h3>
      <button disabled={loading} onClick={reload}>{zh ? '重新检测' : 'Refresh'}</button>
    </div>
    <PanelStatus {...{ language, failed, loading, reload }} />
    {doctor && <table className="diagnostics"><tbody>
      <tr><th>Python</th><td>{doctor.python}</td></tr>
      <tr><th>SQLite FTS5</th><td>{check(doctor.sqlite_fts5)}</td></tr>
      <tr><th>Windows Hello</th><td>{doctor.hello_pending ? '…' : check(doctor.windows_hello)}</td></tr>
      {Object.entries(doctor.tools).map(([tool, paths]) =>
        <tr key={tool}><th>{tool}</th><td>{paths.length ? paths.join(' ') : check(false)}</td></tr>)}
      {Object.entries(doctor.hooks).map(([name, ok]) =>
        <tr key={'hook-' + name}><th>{name} hook</th><td>{check(ok)}</td></tr>)}
    </tbody></table>}
    {(['antigravity', 'claude'] as const).map(target => {
      const info = hooks?.[target]
      const installed = info?.installed
      const action = installed ? 'uninstall' : 'install'
      return <div className="toolbar" key={target}>
        <strong>{target === 'antigravity' ? 'Antigravity' : 'Claude Code'} hook</strong>
        <button disabled={loading || !info || 'error' in info} onClick={() => {
          if (!info || 'error' in info) return
          setPendingHook({ target, action, path: info.path })
        }}>{installed ? (zh ? '卸载' : 'Uninstall') : (zh ? '安装' : 'Install')}</button>
        {info && 'error' in info && <small role="alert">{info.error}</small>}
      </div>
    })}
    {pendingHook && <div className="board-item confirm-box stack" role="status">
      <strong>{zh ? '本机配置变更确认' : 'Confirm local configuration change'}</strong>
      <small>{zh ? '操作者' : 'Operator'}: {zh ? '当前本地用户' : 'Local user'}</small>
      <small>{zh ? '操作内容' : 'Action'}: {pendingHook.target} hook ({pendingHook.action})</small>
      <small>{zh ? '变更范围' : 'Target file'}: <code>{pendingHook.path}</code>（{zh ? '仅修改 AgentDeck Hook 条目并自动备份原文件' : 'updates AgentDeck hook entries only with automatic backup'}）</small>
      <div className="file-list">
        <button type="button" className="primary" disabled={loading} onClick={async () => {
          const req = pendingHook
          setPendingHook(null)
          setLoading(true)
          try {
            await api.installHooks({ target: req.target, action: req.action })
            reload()
          } catch { setFailed(true); setLoading(false) }
        }}>{zh ? '确认执行' : 'Confirm'}</button>
        <button type="button" onClick={() => setPendingHook(null)}>{zh ? '取消' : 'Cancel'}</button>
      </div>
    </div>}
  </>
}

function Config({ language }: { language: Language }) {
  const [config, setConfig] = useState<McpConfig>()
  const [platform, setPlatform] = useState<Exclude<keyof McpConfig, 'codex_toml'>>('antigravity')
  const [failed, setFailed] = useState(false)
  const load = () => {
    setFailed(false)
    api.mcpConfig().then(setConfig).catch(() => setFailed(true))
  }
  useEffect(load, [])
  const json = config ? JSON.stringify(config[platform], null, 2) : ''
  return <>
    <div className="segmented">
      {(['antigravity', 'claude', 'codex', 'cursor'] as const).map((key, i) =>
        <button key={key} aria-pressed={platform === key} onClick={() => setPlatform(key)}>
          {['Antigravity', 'Claude Code', 'Codex', 'Cursor'][i]}
        </button>)}
    </div>
    <PanelStatus language={language} loading={!config} failed={failed} reload={load} />
    {config && <>
      <pre className="code-block wrap">{json}</pre>
      <CopyButton text={json} language={language} />
      {platform === 'codex' && <details><summary>Codex TOML</summary>
        <pre className="code-block wrap">{config.codex_toml}</pre>
        <CopyButton text={config.codex_toml} language={language} />
      </details>}
    </>}
  </>
}

export function SettingsDoctorModal({
  language,
  onClose,
  settings,
  onSave,
  initialTab = 0,
  updateStatus,
  onUpdateStatus,
  onRestarting,
}: ModalProps & {
  settings: Settings
  onSave: (patch: SettingsUpdate) => Promise<void>
  initialTab?: number
  updateStatus: UpdateStatus | null
  onUpdateStatus: (status: UpdateStatus) => void
  onRestarting: () => void
}) {
  const zh = language === 'zh'
  const [tab, setTab] = useState(initialTab)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [permission, setPermission] = useState(() => globalThis.Notification?.permission)
  const zones = ['local', 'UTC', settings.default_timezone, ...(Intl.supportedValuesOf?.('timeZone') ?? [])]
  const tabs = [zh ? '常规' : 'General', 'Agent Doctor', 'MCP', t(language, 'updates')]
  return <Modal wide {...{ language, onClose, busy }} title={t(language, 'settings') + ' & Doctor'}>
    <div className="segmented">
      {tabs.map((label, i) =>
        <button key={i} aria-pressed={tab === i} disabled={busy} onClick={() => setTab(i)}>
          {label}
          {i === 3 && updateStatus?.update_available && <span className="update-dot" aria-hidden="true" />}
        </button>)}
    </div>
    {tab === 0 && <form className="stack" onSubmit={async e => {
      e.preventDefault()
      const data = new FormData(e.currentTarget)
      setBusy(true)
      setFailed(false)
      try {
        await onSave({
          theme: String(data.get('theme')), language: String(data.get('language')),
          default_timezone: String(data.get('timezone')), preferred_ide: String(data.get('ide')),
          toast_enabled: data.has('toast'), human_mention_alerts_enabled: data.has('alerts'),
        })
        onClose()
      } catch { setFailed(true) } finally { setBusy(false) }
    }}>
      <div className="fields">
        <label>{t(language, 'theme')}<select name="theme" defaultValue={settings.theme}>
          {(['dark', 'light', 'glass'] as const).map(theme => <option key={theme} value={theme}>{t(language, theme)}</option>)}
        </select></label>
        <label>{t(language, 'language')}<select name="language" defaultValue={language}>
          <option value="zh">中文</option><option value="en">English</option>
        </select></label>
        <label>{zh ? '默认时区' : 'Time zone'}<select name="timezone" defaultValue={settings.default_timezone}>
          {[...new Set(zones)].map(zone => <option key={zone}>{zone}</option>)}
        </select></label>
        <label>{zh ? '首选 IDE' : 'Preferred IDE'}<select name="ide" defaultValue={settings.preferred_ide}>
          {['auto', 'code', 'cursor', 'antigravity'].map((ide, i) =>
            <option key={ide} value={ide}>{[zh ? '自动' : 'Auto', 'VS Code', 'Cursor', 'Antigravity'][i]}</option>)}
        </select></label>
      </div>
      <label><input type="checkbox" name="toast" defaultChecked={settings.toast_enabled} /> {t(language, 'toast')}</label>
      <label><input type="checkbox" name="alerts" defaultChecked={settings.human_mention_alerts_enabled} />
        {zh ? ' @Human 提醒及提示音' : ' @Human alerts and sound'}</label>
      {permission === 'default' && <button type="button" onClick={() =>
        Notification.requestPermission().then(setPermission).catch(() => setFailed(true))}>
        {zh ? '允许桌面通知' : 'Allow desktop notifications'}
      </button>}
      {permission === 'denied' && <small>{zh ? '浏览器已阻止通知' : 'Notifications blocked by browser'}</small>}
      {failed && <p role="alert">{zh ? '操作失败' : 'Action failed'}</p>}
      <button disabled={busy} className="primary">{zh ? '保存' : 'Save'}</button>
    </form>}
    {tab === 1 && <Diagnostics language={language} />}
    {tab === 2 && <Config language={language} />}
    {tab === 3 && <UpdatePanel
      language={language}
      settings={settings}
      status={updateStatus}
      onStatus={onUpdateStatus}
      onSaveSettings={onSave}
      onRestarting={onRestarting}
    />}
  </Modal>
}
