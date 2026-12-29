import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import { buildInvitePrompt, isValidHandle, type InviteMode, type InvitePlatform } from '../invitePrompt.ts'
import { t, type Language } from '../i18n.ts'
import type { McpConfig, Member, Message } from '../types.ts'
import { Modal, type ModalProps } from './AuthModal.tsx'

export function CopyButton({ text, language }: { text: string; language: Language }) {
  const [copied, setCopied] = useState<string>()
  const [failed, setFailed] = useState(false)
  const zh = language === 'zh'
  return <button className="primary" disabled={!text} onClick={async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(text)
      setFailed(false)
    } catch { setFailed(true) }
  }}>{failed ? (zh ? '复制失败，请手动复制' : 'Copy failed. Select text manually')
    : copied === text ? (zh ? '已复制' : 'Copied') : (zh ? '复制' : 'Copy')}</button>
}

export function InviteAgentModal({
  language, onClose, room, humanHandle, collabDir, members = [], messages = [], onTestMention,
}: ModalProps & {
  room: string
  humanHandle: string
  collabDir?: string | null
  members?: readonly Member[]
  messages?: readonly Message[]
  onTestMention?: (handle: string) => Promise<number | null>
}) {
  const zh = language === 'zh'
  const [platform, setPlatform] = useState<InvitePlatform>('antigravity')
  const [mode, setMode] = useState<InviteMode>('mcp')
  const [handle, setHandle] = useState('')
  const [mcpConfig, setMcpConfig] = useState<McpConfig | null>(null)
  const [testSeq, setTestSeq] = useState<number | null>(null)
  const [testBusy, setTestBusy] = useState(false)
  const [testNotice, setTestNotice] = useState<string | null>(null)

  const origin = typeof window !== 'undefined' && /^https?:\/\//.test(window.location.origin)
    ? window.location.origin
    : 'http://localhost:42917'
  const port = typeof window !== 'undefined' && window.location.port ? window.location.port : '42917'
  const valid = isValidHandle(handle, humanHandle)
  const prompt = valid ? buildInvitePrompt({ platform, mode, handle, humanHandle, room, serverUrl: origin }) : ''

  useEffect(() => {
    if (mode !== 'mcp' || mcpConfig) return
    let active = true
    api.mcpConfig().then(cfg => { if (active) setMcpConfig(cfg) }).catch(() => {})
    return () => { active = false }
  }, [mode, mcpConfig])

  const matchedMember = valid
    ? members.find(m => m.handle.toLowerCase() === handle.toLowerCase())
    : undefined
  const testMessage = testSeq != null ? messages.find(m => m.seq === testSeq) : undefined
  const testAck = matchedMember && testMessage?.acks?.find(a => a.conv_id === matchedMember.conv_id)
  const isJoined = Boolean(matchedMember)
  const isDelivered = testAck?.status === 'delivered' || testAck?.status === 'acked'
  const isAcked = testAck?.status === 'acked'

  const platformNames: Record<InvitePlatform, string> = {
    antigravity: 'Antigravity', codex: 'Codex', claude: 'Claude Code', other: zh ? '其他' : 'Other',
  }
  const modeNames: Record<InviteMode, string> = {
    mcp: 'MCP Native', powershell: 'PowerShell CLI', bash: 'Bash CLI',
  }
  const mcpSnippet = mcpConfig
    ? (platform === 'codex'
      ? mcpConfig.codex_toml
      : JSON.stringify(mcpConfig[platform === 'claude' ? 'claude' : 'antigravity'], null, 2))
    : ''

  async function runTestMention() {
    if (!valid || !onTestMention) return
    setTestBusy(true)
    setTestNotice(null)
    try {
      const seq = await onTestMention(handle)
      if (seq != null) {
        setTestSeq(seq)
        setTestNotice(zh ? `已发送测试提及 #${seq}，正在追踪回执状态…` : `Sent test mention #${seq}; tracking receipt…`)
      } else {
        setTestNotice(zh ? '已取消认证或尚未设置本地密码。' : 'Verification cancelled or local password not set yet.')
      }
    } catch (err) {
      setTestNotice(err instanceof Error ? err.message : (zh ? '测试提及发送失败' : 'Failed to send test mention'))
    } finally {
      setTestBusy(false)
    }
  }

  return <Modal wide {...{ language, onClose }} title={t(language, 'invite') + ' · #' + room}>
    <div className="board-item scope-box">
      <div className="toolbar">
        <small>
          {zh ? '当前配置' : 'Current setup'}: <strong>{platformNames[platform]}</strong> ·{' '}
          <strong>{modeNames[mode]}</strong> · <code>{origin}</code> ({zh ? '端口' : 'Port'} {port})
        </small>
      </div>
      {collabDir && <small>
        {zh ? '本房间授权工作区目录' : 'Authorized room workspace'}: <code>{collabDir}</code>
      </small>}
    </div>
    <label>{zh ? '助手名称' : 'Agent handle'}
      <input data-focus placeholder="Reviewer" value={handle} maxLength={64} aria-invalid={!!handle && !valid}
        onChange={e => { setHandle(e.target.value.replace(/^@/, '')); setTestSeq(null); setTestNotice(null) }} />
    </label>
    {!valid && <small>{zh ? '请以英文字母开头，可包含数字、下划线和连字符，不能使用保留名称。'
      : 'Start with a letter. Use letters, numbers, underscores or hyphens. Reserved names are unavailable.'}</small>}
    <div className="segmented" role="group" aria-label={zh ? '平台' : 'Platform'}>
      {(['antigravity', 'codex', 'claude', 'other'] as const).map((key, i) =>
        <button key={key} aria-pressed={platform === key} onClick={() => setPlatform(key)}>
          {['Antigravity', 'Codex', 'Claude', zh ? '其他' : 'Other'][i]}
        </button>)}
    </div>
    <div className="segmented" role="group" aria-label={zh ? '邀请方式' : 'Invite mode'}>
      {(['mcp', 'powershell', 'bash'] as const).map((key, i) =>
        <button key={key} aria-pressed={mode === key} onClick={() => setMode(key)}>
          {['MCP Native', 'PowerShell', 'Bash'][i]}
        </button>)}
    </div>
    <div className="toolbar">
      <div className="file-list">
        <CopyButton text={prompt} language={language} />
        {onTestMention && <button type="button" disabled={!valid || !isJoined || testBusy}
          onClick={() => void runTestMention()}>
          {testBusy ? (zh ? '发送中…' : 'Sending…') : (zh ? '发送测试提及' : 'Send test mention')}
        </button>}
      </div>
      {valid && <div className="file-list">
        <span className="file-chip" style={{ color: isJoined ? 'var(--success)' : 'var(--muted)' }}>
          {isJoined ? '✓ ' : '○ '}{zh ? '已加入' : 'Joined'}
        </span>
        <span className="file-chip" style={{ color: isDelivered ? 'var(--accent)' : 'var(--muted)' }}>
          {isDelivered ? '✓ ' : '○ '}{zh ? '已投递' : 'Delivered'}
        </span>
        <span className="file-chip" style={{ color: isAcked ? 'var(--success)' : 'var(--muted)' }}>
          {isAcked ? '✓ ' : '○ '}{zh ? '已确认' : 'Acked'}
        </span>
      </div>}
    </div>
    {valid && !isJoined && <small>{zh ? '待助手执行 join 后即可点击「发送测试提及」验证端到端回执。'
      : 'Once the agent joins, click "Send test mention" to verify delivery and ack.'}</small>}
    {testNotice && <small role="status">{testNotice}</small>}
    {mode === 'mcp' && mcpSnippet && <details className="board-item">
      <summary style={{ cursor: 'pointer' }}>
        {zh ? '首次配置：展开查看本机 MCP 配置片段（含实际端口）' : 'First-time setup: expand local MCP config snippet (current port)'}
      </summary>
      <pre className="code-block wrap invite-pre" style={{ marginTop: 8 }}>{mcpSnippet}</pre>
      <div style={{ marginTop: 8 }}><CopyButton text={mcpSnippet} language={language} /></div>
    </details>}
    {prompt && <pre className="code-block wrap invite-pre">{prompt}</pre>}
  </Modal>
}
