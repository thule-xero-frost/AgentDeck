import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { api, ApiError } from '../api.ts'
import { transitionUnlock, type Unlock } from '../composerHelpers.ts'
import { t, type Language } from '../i18n.ts'
import type { AuthMode, AuthProof, AuthStatus } from '../types.ts'
import { authenticateWindowsHello, registerWindowsHello, windowsHelloAvailable } from '../webauthn.ts'

export interface ModalProps {
  language: Language
  onClose: () => void
}

export function Modal({ language, onClose, title, children, busy, wide }: ModalProps & {
  title: string; children: ReactNode; busy?: boolean; wide?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    dialog.querySelector<HTMLElement>('[data-focus]')?.focus()
    return () => dialog.close()
  }, [])
  return <dialog ref={ref} aria-labelledby={id} className={'modal' + (wide ? ' wide' : '')}
    onCancel={e => { e.preventDefault(); if (!busy) onClose() }}>
    <header className="panel-header">
      <h2 id={id}>{title}</h2>
      <button type="button" disabled={busy} aria-label={t(language, 'close')} onClick={onClose}>✕</button>
    </header>
    <div className="modal-body stack">{children}</div>
  </dialog>
}

export function useAuth() {
  const [status, setStatus] = useState<AuthStatus>()
  const [seconds, setSeconds] = useState(0)
  const grant = useRef<Unlock>(null)
  const generation = useRef(0)
  const mode = useRef<AuthMode>('strict')
  const clear = useCallback((type: 'lock' | 'passwordChanged' = 'lock') => {
    ++generation.current
    grant.current = transitionUnlock(grant.current, { type }, mode.current, Date.now())
    setSeconds(0)
  }, [])
  // Recheck the absolute deadline at point of use even if background timers were throttled.
  const token = useCallback(() => {
    const now = Date.now()
    grant.current = transitionUnlock(grant.current, { type: 'tick' }, mode.current, now)
    setSeconds(grant.current ? Math.ceil((grant.current.expiresAt - now) / 1000) : 0)
    return grant.current?.token
  }, [])
  const refresh = useCallback(async () => {
    const id = generation.current
    let next: AuthStatus
    try {
      next = await api.authStatus(token())
    } catch (error) {
      if (generation.current !== id || !(error instanceof ApiError && error.status === 403)) throw error
      next = await api.authStatus()
    }
    if (generation.current !== id) return
    mode.current = next.auth_mode
    if (next.auth_mode === 'strict' || !next.unlocked) clear()
    setStatus(next)
  }, [clear, token])
  const sync = useCallback(() => { void refresh().catch(() => {}) }, [refresh])
  useEffect(() => {
    sync()
    const poll = window.setInterval(sync, 30000)
    const hide = () => clear()
    window.addEventListener('pagehide', hide)
    window.addEventListener('focus', sync)
    return () => {
      window.clearInterval(poll)
      window.removeEventListener('pagehide', hide)
      window.removeEventListener('focus', sync)
    }
  }, [clear, sync])
  const unlocked = seconds > 0
  useEffect(() => {
    if (!unlocked) return
    const timer = window.setInterval(token, 500)
    const expiry = window.setTimeout(token, Math.max(0, (grant.current?.expiresAt ?? 0) - Date.now()))
    return () => { window.clearInterval(timer); window.clearTimeout(expiry) }
  }, [unlocked, token])

  async function unlock(proof: AuthProof) {
    if (!status || mode.current !== 'session_unlock') throw new Error('Locked')
    const id = ++generation.current
    const start = Date.now()
    const result = await api.unlock(proof)
    if (id !== generation.current) throw new Error('Locked')
    grant.current = transitionUnlock(null, {
      type: 'unlock', token: result.token, minutes: status.unlock_ttl_minutes,
    }, mode.current, start)
    ++generation.current
    if (!token()) throw new Error('Expired')
  }
  async function lock() {
    clear()
    await api.lock()
  }
  async function switchMode(next: AuthMode, proof: AuthProof) {
    clear()
    await api.setAuthMode(next, proof)
    mode.current = next
    clear()
    setStatus(previous => previous && { ...previous, auth_mode: next, unlocked: false })
  }
  const countdown = Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0')
  return { status, clear, refresh, sync, token, unlocked, unlock, lock, countdown, switchMode }
}

export type Auth = ReturnType<typeof useAuth>

async function helloProof(): Promise<AuthProof> {
  return { credential: await authenticateWindowsHello(await api.challenge()) }
}

function useHello() {
  const [available, setAvailable] = useState(false)
  useEffect(() => { void windowsHelloAvailable().then(setAvailable) }, [])
  return available
}

export function PasswordPromptModal({ language, onClose, status, onConfirm }: ModalProps & {
  status: AuthStatus; onConfirm: (proof: AuthProof) => Promise<void>
}) {
  const zh = language === 'zh'
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const hello = useHello()
  const password = useRef<HTMLInputElement>(null)
  const title = status.auth_mode === 'strict' ? (zh ? '验证本次发送' : 'Verify this send')
    : (zh ? '解锁并发送' : 'Unlock and send') + ' · ' + status.unlock_ttl_minutes + ' min'
  async function confirm(useKey: boolean) {
    setBusy(true)
    setFailed(false)
    try {
      const value = password.current!.value
      password.current!.value = ''
      await onConfirm(useKey ? await helloProof() : { password: value })
      onClose()
    } catch {
      setFailed(true)
    } finally { setBusy(false) }
  }
  return <Modal {...{ language, onClose, title, busy }}>
    <form className="stack" onSubmit={e => { e.preventDefault(); void confirm(false) }}>
      <label>{zh ? '密码' : 'Password'}
        <input type="password" ref={password} autoComplete="off" required data-focus disabled={busy} />
      </label>
      {failed && <p role="alert">{zh ? '发送失败，请检查验证信息和连接。' : 'Send failed. Check your proof and connection.'}</p>}
      <div className="file-list">
        <button className="primary" disabled={busy}>{busy ? '…' : t(language, 'send')}</button>
        {hello && status.credentials.length > 0 &&
          <button type="button" disabled={busy} onClick={() => confirm(true)}>Windows Hello</button>}
      </div>
    </form>
  </Modal>
}

export function AuthModal({ language, onClose, auth }: ModalProps & { auth: Auth }) {
  const zh = language === 'zh'
  const { status } = auth
  const hello = useHello()
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState('')
  const password = useRef<HTMLInputElement>(null)
  const next = useRef<HTMLInputElement>(null)
  const repeat = useRef<HTMLInputElement>(null)
  const label = useRef<HTMLInputElement>(null)
  useEffect(auth.sync, [auth.sync])
  async function run(action: () => Promise<unknown>) {
    setBusy(true)
    setResult('')
    try {
      await action()
      await auth.refresh()
      setResult(zh ? '操作成功' : 'Done')
    } catch {
      setResult(zh ? '操作失败，请检查密码、设备和连接。' : 'Action failed. Check your password, device and connection.')
    } finally {
      for (const field of [password, next, repeat]) if (field.current) field.current.value = ''
      setBusy(false)
    }
  }
  const current = () => password.current?.value ?? ''
  const timed = status?.auth_mode === 'session_unlock'
  const switchLabel = timed ? t(language, 'strict') : (zh ? '内存限时解锁' : 'Timed unlock in RAM')
  function proofButtons(title: string, action: (proof: AuthProof) => Promise<unknown>) {
    return <div className="file-list">
      <button onClick={() => run(() => action({ password: current() }))}>{title}</button>
      {hello && !!status?.credentials.length &&
        <button onClick={() => run(async () => action(await helloProof()))}>{title} · Hello</button>}
    </div>
  }
  return <Modal {...{ language, onClose, busy }} title={zh ? '身份验证' : 'Authentication'}>
    {result && <p role="status">{result}</p>}
    {!status ? <button onClick={() => run(auth.refresh)}>{t(language, 'retry')}</button> :
      <fieldset className="stack" disabled={busy}>
        {status.password_set && <>
          <label>{zh ? '当前密码' : 'Current password'}
            <input type="password" ref={password} data-focus autoComplete="off" />
          </label>
          <strong>{timed ? t(language, 'session') + ' · RAM' : t(language, 'strict')}</strong>
          {timed && <>
            <label>{zh ? '解锁时长（分钟）' : 'Unlock duration (minutes)'}
              <select value={status.unlock_ttl_minutes} onChange={e => {
                const minutes = Number(e.target.value)
                void run(async () => {
                  if (auth.unlocked) await auth.lock()
                  await api.updateSettings({ unlock_ttl_minutes: minutes })
                })
              }}>
                {[...new Set([5, 15, 30, 60, 120, status.unlock_ttl_minutes])].map(n => <option key={n}>{n}</option>)}
              </select>
            </label>
            {auth.unlocked ? <button className="primary" onClick={() => run(auth.lock)}>
              {t(language, 'lock')} · {auth.countdown}
            </button> : proofButtons(zh ? '立即解锁' : 'Unlock now', auth.unlock)}
          </>}
          <small>{zh ? '切换验证方式' : 'Switch authentication mode'}</small>
          {proofButtons(switchLabel, proof => auth.switchMode(timed ? 'strict' : 'session_unlock', proof))}
          <h3>Windows Hello</h3>
          {status.credentials.map(key => <div className="toolbar" key={key.credential_id}>
            <span>{key.label || 'Windows Hello'} · {key.created_at.slice(0, 10)}</span>
            <button onClick={() => run(() => api.deleteCredential(key.credential_id, { password: current() }))}>
              {zh ? '用密码删除' : 'Delete with password'}
            </button>
          </div>)}
          {hello ? <div className="file-list">
            <input ref={label} placeholder={zh ? '设备名称' : 'Device name'} aria-label={zh ? '设备名称' : 'Device name'} />
            <button onClick={() => run(async () => {
              const options = await api.registrationOptions(current())
              await api.verifyRegistration(await registerWindowsHello(options), label.current?.value.trim() || 'Windows Hello')
            })}>{zh ? '注册' : 'Register'}</button>
          </div> : <small>{zh ? '此设备不可用' : 'Unavailable on this device'}</small>}
        </>}
        <form className="stack" onSubmit={e => {
          e.preventDefault()
          if (next.current!.value !== repeat.current!.value) {
            setResult(zh ? '两次密码不一致' : 'Passwords do not match')
            return
          }
          void run(async () => {
            auth.clear('passwordChanged')
            if (status.password_set) await api.changePassword(current(), next.current!.value)
            else await api.setupPassword(next.current!.value)
          })
        }}>
          <label>{zh ? '新密码' : 'New password'}
            <input type="password" required autoComplete="new-password" data-focus ref={next} />
          </label>
          <label>{zh ? '确认密码' : 'Confirm password'}
            <input type="password" required autoComplete="new-password" ref={repeat} />
          </label>
          <button className="primary">{status.password_set ? (zh ? '更改密码' : 'Change password')
            : (zh ? '设置密码' : 'Set password')}</button>
        </form>
      </fieldset>}
  </Modal>
}
