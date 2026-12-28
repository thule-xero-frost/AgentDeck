import { useState } from 'react'
import { buildInvitePrompt, isValidHandle, type InviteMode, type InvitePlatform } from '../invitePrompt.ts'
import { t, type Language } from '../i18n.ts'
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

export function InviteAgentModal({ language, onClose, room, humanHandle }: ModalProps & {
  room: string; humanHandle: string
}) {
  const zh = language === 'zh'
  const [platform, setPlatform] = useState<InvitePlatform>('antigravity')
  const [mode, setMode] = useState<InviteMode>('powershell')
  const [handle, setHandle] = useState('')
  const valid = isValidHandle(handle, humanHandle)
  const prompt = valid ? buildInvitePrompt({ platform, mode, handle, humanHandle, room }) : ''
  return <Modal wide {...{ language, onClose }} title={t(language, 'invite') + ' · #' + room}>
    <label>{zh ? '助手名称' : 'Agent handle'}
      <input data-focus placeholder="Reviewer" value={handle} maxLength={64} aria-invalid={!!handle && !valid}
        onChange={e => setHandle(e.target.value.replace(/^@/, ''))} />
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
      {(['powershell', 'bash', 'mcp'] as const).map((key, i) =>
        <button key={key} aria-pressed={mode === key} onClick={() => setMode(key)}>
          {['PowerShell', 'Bash', 'MCP Native'][i]}
        </button>)}
    </div>
    {prompt && <pre className="code-block wrap">{prompt}</pre>}
    <CopyButton text={prompt} language={language} />
  </Modal>
}
