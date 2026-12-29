import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import { formatWorkflowHash, resolveRoomFilePath, selectWorkflow } from '../liveHelpers.ts'
import type { AgentIdentity, Workflow, WorkflowSubmit } from '../types.ts'
import { PanelStatus, type RoomPanelProps } from './BoardBar.tsx'
import type { PreviewFile } from './MessageItem.tsx'

const phases = ['independent_analysis', 'serial_consensus', 'completed'] as const
const verdicts = ['clean_pass', 'no_edit', 'minor_edit', 'substantive_edit'] as const
const labels = {
  zh: { independent_analysis: '独立分析', serial_consensus: '轮流达成共识', completed: '已完成',
    clean_pass: '通过', no_edit: '无修改', minor_edit: '小幅修改', substantive_edit: '实质修改',
    paused: '已暂停', cancelled: '已取消', active: '进行中' },
  en: { independent_analysis: 'Independent analysis', serial_consensus: 'Serial consensus', completed: 'Completed',
    clean_pass: 'Clean pass', no_edit: 'No edit', minor_edit: 'Minor edit', substantive_edit: 'Substantive edit',
    paused: 'Paused', cancelled: 'Cancelled', active: 'Active' },
}

type People = readonly AgentIdentity[]
function participant(id: string, members: People) {
  const person = members.find(member => member.conv_id === id)
  return person ? '@' + person.handle : id
}

export function WorkflowBanner({ workflow, language, members = [], onOpen }: {
  workflow?: Workflow | null; language: Language; members?: People; onOpen?: () => void
}) {
  if (!workflow) return null
  const zh = language === 'zh'
  const { phase, status, clean_passes, target_passes, current_turn } = workflow
  const streak = zh ? '连续通过' : 'Clean streak'
  return <div className="toolbar workflow-banner">
    <strong>{workflow.title || workflow.goal}</strong>
    <span>{labels[language][phase]}{phase !== 'completed' && ' · ' + labels[language][status]}</span>
    {current_turn && <strong style={{ color: 'var(--accent)' }}>
      {zh ? '当前轮次 ' : 'Turn '}{participant(current_turn, members)}
    </strong>}
    <div className="file-list">
      <progress aria-label={streak} max={target_passes} value={clean_passes} style={{ width: 78, accentColor: 'var(--success)' }} />
      <small className="metric">{streak} {clean_passes}/{target_passes}</small>
      {onOpen && <button type="button" onClick={onOpen}>{t(language, 'workflows')}</button>}
    </div>
  </div>
}

export interface WorkflowDraft {
  content: string
  verdict: string
  artifactPath: string
  messageSeq: string
  silent: boolean
  baseVersion: number
}

interface WorkflowPanelProps extends RoomPanelProps {
  members?: People
  onChange?: (workflow: Workflow) => void
  onJump?: (seq: number) => void
  onPreview?: PreviewFile
  initialWorkflowId?: number | null
  draftStore?: Record<string, WorkflowDraft>
}

export function WorkflowPanel(props: WorkflowPanelProps) {
  return <Runner key={props.room.slug} {...props} />
}

function Runner({
  room, language, members = [], refreshKey, onChange, onJump, onPreview, initialWorkflowId, draftStore,
}: WorkflowPanelProps) {
  const { slug } = room
  const zh = language === 'zh'
  const text = labels[language]
  const [items, setItems] = useState<Workflow[]>([])
  const [selectedId, setSelectedId] = useState<number | null>(initialWorkflowId ?? null)
  const [workflow, setWorkflow] = useState<Workflow | null>()
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const [conflict, setConflict] = useState(false)
  const [copiedId, setCopiedId] = useState<number | null>(null)
  const [unsent, setUnsent] = useState('')
  const [goal, setGoal] = useState('')
  const [participants, setParticipants] = useState('')
  const [blindIndependent, setBlindIndependent] = useState(true)
  const [allowVoteOnly, setAllowVoteOnly] = useState(false)
  const [restarting, setRestarting] = useState(false)
  const localDrafts = useRef<Record<string, WorkflowDraft>>({})
  const drafts = draftStore ?? localDrafts.current
  const [submitter, setSubmitter] = useState('')
  const [draftTick, setDraftTick] = useState(0)
  const ids = participants.trim().split(/[\s,，]+/).filter(Boolean)
  const request = useRef(0)
  const mounted = useRef(false)
  const selectedRef = useRef<number | null>(selectedId)
  selectedRef.current = selectedId
  useEffect(() => {
    if (initialWorkflowId != null) setSelectedId(initialWorkflowId)
  }, [initialWorkflowId])
  const reload = useCallback(async (preferId?: number | null) => {
    const id = ++request.current
    setLoading(true)
    setFailed(false)
    try {
      const list = await api.workflows(slug)
      if (request.current === id) {
        setItems(list)
        const targetId = preferId !== undefined ? preferId : selectedRef.current
        setWorkflow(current => {
          const picked = selectWorkflow(list, targetId, current)
          if (picked) setSelectedId(picked.id)
          return picked
        })
      }
    } catch {
      if (request.current === id) setFailed(true)
    } finally {
      if (request.current === id) setLoading(false)
    }
  }, [slug])
  useEffect(() => {
    mounted.current = true
    void reload()
    return () => { mounted.current = false; ++request.current }
  }, [reload, refreshKey])

  function chooseWorkflow(target: Workflow) {
    setSelectedId(target.id)
    setWorkflow(target)
    setRestarting(false)
    setErrorMsg(null)
    if (typeof window !== 'undefined' && window.history?.replaceState) {
      try {
        window.history.replaceState(null, '', formatWorkflowHash(slug, target.id))
      } catch { /* Ignore history restrictions. */ }
    }
  }

  async function copyLink(wfId: number) {
    try {
      const href = window.location.origin + window.location.pathname + formatWorkflowHash(slug, wfId)
      await navigator.clipboard.writeText(href)
      setCopiedId(wfId)
      window.setTimeout(() => setCopiedId(c => (c === wfId ? null : c)), 1800)
    } catch { /* Ignore clipboard errors. */ }
  }

  async function write(action: () => Promise<Workflow>, draft = '', clearDraftKey?: string) {
    setBusy(true)
    setConflict(false)
    setFailed(false)
    setErrorMsg(null)
    try {
      const next = await action()
      if (!mounted.current) return
      if (clearDraftKey) {
        delete drafts[clearDraftKey]
        setDraftTick(n => n + 1)
      }
      setSelectedId(next.id)
      setWorkflow(current => (current && current.id === next.id && current.version > next.version) ? current : next)
      setItems(old => [next, ...old.filter(w => w.id !== next.id)].sort((a, b) => {
        const aOpen = (a.status === 'active' || a.status === 'paused') && a.phase !== 'completed' ? 0 : 1
        const bOpen = (b.status === 'active' || b.status === 'paused') && b.phase !== 'completed' ? 0 : 1
        return aOpen - bOpen || b.id - a.id
      }))
      onChange?.(next)
    } catch (error) {
      if (!mounted.current) return
      if (error instanceof ApiError && error.status === 409) {
        // Do not replay a submission on a different turn.
        setConflict(true)
        if (draft) setUnsent(draft)
        await reload()
      } else if (error instanceof ApiError && error.status === 400) {
        setErrorMsg(error.message)
      } else setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  const disabled = loading || busy
  const wf = workflow
  const hasOpen = items.some(w => (w.status === 'active' || w.status === 'paused') && w.phase !== 'completed')
  const canStartNew = !hasOpen
  const isClosed = !wf || wf.phase === 'completed' || wf.status === 'cancelled'
  const defaultSubmitter = wf && wf.phase === 'independent_analysis'
    ? (wf.participants.find(id => !wf.submissions.some(s => s.conv_id === id && s.phase === 'independent_analysis')) ?? wf.participants[0] ?? '')
    : ''
  const activeActor = wf
    ? (wf.current_turn ?? (wf.participants.includes(submitter) ? submitter : defaultSubmitter))
    : ''
  const draftKey = wf && activeActor ? `${slug}:${wf.id}:${wf.phase}:${activeActor}` : ''
  void draftTick
  const currentDraft: WorkflowDraft = (draftKey && drafts[draftKey]) || {
    content: '', verdict: '', artifactPath: '', messageSeq: '', silent: false, baseVersion: wf?.version ?? 1,
  }
  function updateDraft(patch: Partial<WorkflowDraft>) {
    if (!draftKey || !wf) return
    const base = drafts[draftKey] ?? {
      content: '', verdict: '', artifactPath: '', messageSeq: '', silent: false, baseVersion: wf.version,
    }
    drafts[draftKey] = { ...base, ...patch }
    setDraftTick(n => n + 1)
  }
  function clearDraft() {
    if (!draftKey) return
    delete drafts[draftKey]
    setDraftTick(n => n + 1)
  }
  const hasDraftInput = Boolean(currentDraft.content.trim() || currentDraft.artifactPath.trim() || currentDraft.messageSeq.trim())
  const draftStale = Boolean(wf && hasDraftInput && currentDraft.baseVersion < wf.version)
  return <section style={{ display: 'grid', gap: 12 }}>
    <header className="toolbar">
      <h2>{t(language, 'workflows')}</h2>
      <div className="file-list">
        {wf && canStartNew && !restarting && <button type="button" className="primary" disabled={disabled}
          onClick={() => setRestarting(true)}>{zh ? '发起新工作流' : 'New workflow'}</button>}
        <button type="button" disabled={disabled} onClick={() => void reload()}>{zh ? '刷新' : 'Refresh'}</button>
      </div>
    </header>
    {items.length > 0 && <div className="file-list" role="tablist" aria-label={zh ? '工作流历史' : 'Workflow history'}>
      {items.map(item => <button key={item.id} type="button" role="tab"
        aria-selected={wf?.id === item.id}
        className={wf?.id === item.id ? 'primary' : undefined}
        onClick={() => chooseWorkflow(item)}>
        #{item.id} · {(item.title || item.goal).slice(0, 22)} · {text[item.status]}
      </button>)}
    </div>}
    {conflict && <p role="alert" style={{ color: 'var(--warning)' }}>
      {zh ? '工作流已变更，本次操作未生效。请核对最新阶段和轮次。'
        : 'The workflow changed. Your action was not applied. Review the latest stage and turn.'}
    </p>}
    {unsent && <div className="board-item">
      <label>{zh ? '冲突前的未提交内容' : 'Unsent draft from the conflict'}
        <textarea readOnly value={unsent} />
      </label>
      <button type="button" onClick={() => setUnsent('')}>{t(language, 'close')}</button>
    </div>}
    {errorMsg && <p role="alert" style={{ color: 'var(--danger)' }}>{errorMsg}</p>}
    <PanelStatus language={language} loading={loading} failed={failed} reload={reload} />
    {(wf === null || restarting) && <form className="task-column" onSubmit={e => {
      e.preventDefault()
      const data = new FormData(e.currentTarget)
      void write(async () => {
        const created = await api.createWorkflow(slug, {
          goal: goal.trim(), participants: ids, title: String(data.get('title')).trim(),
          target_passes: Number(data.get('passes')), consensus_file: String(data.get('file')).trim() || null,
          blind_independent: blindIndependent, allow_vote_only: allowVoteOnly,
        })
        setRestarting(false)
        return created
      })
    }}>
      <label>{zh ? '标题' : 'Title'} <input name="title" /></label>
      <label>{zh ? '目标' : 'Goal'} <textarea required value={goal} onChange={e => setGoal(e.target.value)} /></label>
      <label>{zh ? '按顺序填写参与者（用逗号分隔）' : 'Participants in turn order (comma-separated)'}
        <input required style={{ width: '100%' }} value={participants} onChange={e => setParticipants(e.target.value)} />
      </label>
      {!!members.length && <div className="file-list">
        {members.map(member => <button key={member.conv_id} type="button" disabled={ids.includes('@' + member.handle)}
          onClick={() => setParticipants([...ids, '@' + member.handle].join(', '))}>@{member.handle}</button>)}
      </div>}
      <label>{zh ? '连续通过目标' : 'Required clean passes'} <input type="number" name="passes" min={1} required defaultValue={1} /></label>
      <label>{zh ? '共识文件' : 'Consensus file'} <input name="file" /></label>
      <label><input type="checkbox" checked={blindIndependent} onChange={e => setBlindIndependent(e.target.checked)} />
        {' '}{zh ? '独立提交后统一公开（盲审隔离）' : 'Blind independent phase (reveal after all submit)'}</label>
      <label><input type="checkbox" checked={allowVoteOnly} onChange={e => setAllowVoteOnly(e.target.checked)} />
        {' '}{zh ? '允许纯投票定稿（无正文/文件也可完成）' : 'Allow vote-only completion without deliverable'}</label>
      <button className="primary" disabled={disabled || !goal.trim() || !ids.length || new Set(ids).size !== ids.length}>
        {zh ? '启动工作流' : 'Start workflow'}
      </button>
    </form>}
    {wf && <>
      <WorkflowBanner workflow={wf} language={language} members={members} />
      <div className="toolbar">
        <small>
          #{wf.id} · v{wf.version} · {text[wf.status]} · {new Date(wf.created_at).toLocaleString(language)}
          {isClosed && (zh ? '（历史只读）' : ' (read-only history)')}
        </small>
        <div className="file-list">
          <button type="button" onClick={() => void copyLink(wf.id)}>
            {copiedId === wf.id ? (zh ? '已复制链接' : 'Link copied') : `#workflow-${wf.id}`}
          </button>
          {!isClosed && wf.status === 'active' && <button type="button" disabled={disabled}
            onClick={() => void write(() => api.updateWorkflow(slug, wf.id, { version: wf.version, status: 'paused' }))}>
            {zh ? '暂停' : 'Pause'}
          </button>}
          {!isClosed && wf.status === 'paused' && <button type="button" className="primary" disabled={disabled}
            onClick={() => void write(() => api.updateWorkflow(slug, wf.id, { version: wf.version, status: 'active' }))}>
            {zh ? '恢复' : 'Resume'}
          </button>}
          {!isClosed && <button type="button" disabled={disabled}
            onClick={() => void write(() => api.updateWorkflow(slug, wf.id, { version: wf.version, status: 'cancelled' }))}>
            {zh ? '取消流程' : 'Cancel'}
          </button>}
        </div>
      </div>
      {wf.title && <p>{wf.goal}</p>}
      <ol className="stepper">{phases.map((phase, i) =>
        <li key={phase} aria-current={wf.phase === phase ? 'step' : undefined}
          data-complete={i < phases.indexOf(wf.phase)}>{text[phase]}</li>)}</ol>
      {wf.consensus_file && <div className="file-list">
        {onPreview
          ? <button type="button" className="file-chip"
              onClick={() => onPreview(resolveRoomFilePath(room, wf.consensus_file!), null, null, wf.consensus_file)}>
              {t(language, 'preview')} · {wf.consensus_file}
            </button>
          : <code>{wf.consensus_file}</code>}
      </div>}
      {wf.consensus && <section className="board-item">
        <h3>{zh ? '当前共识' : 'Current consensus'}</h3>
        <p style={{ whiteSpace: 'pre-wrap' }}>{wf.consensus}</p>
      </section>}
      {wf.submissions_hidden && <div className="board-item" role="status" style={{ borderColor: 'var(--accent)' }}>
        <small style={{ color: 'var(--accent)' }}>
          {zh
            ? `盲审独立阶段进行中（已提交 ${wf.submissions.filter(s => s.phase === 'independent_analysis').length}/${wf.participants.length}）：全员提交前隐藏所有正文与产物，交齐后统一公开。请直接提交到流程内，避免在公共聊天泄露观点。`
            : `Blind independent phase (${wf.submissions.filter(s => s.phase === 'independent_analysis').length}/${wf.participants.length} submitted): drafts and artifacts stay hidden until all participants submit.`}
        </small>
      </div>}
      {wf.participants.map(id => {
        const submissions = wf.submissions.filter(s => s.conv_id === id)
        return <article className="task-card" key={id}>
          <div className="toolbar">
            <strong>{participant(id, members)}</strong>
            {wf.current_turn === id && <span style={{ color: 'var(--accent)' }}>{zh ? '当前轮次' : 'Current turn'}</span>}
            {!submissions.length && <small>{zh ? '未提交' : 'Awaiting submission'}</small>}
          </div>
          {submissions.map(s => <div key={s.phase}>
            <small>{text[s.phase]}{s.verdict && ' · ' + text[s.verdict]} · {new Date(s.submitted_at).toLocaleString(language)}</small>
            {s.hidden
              ? <p><small>{zh ? '🔒 已提交独立稿，等待所有参与者交齐后统一揭示。' : '🔒 Independent draft submitted; revealed once all participants submit.'}</small></p>
              : <>
                <p style={{ whiteSpace: 'pre-wrap' }}>{s.content}</p>
                <div className="file-list">
                  {s.message_seq && (onJump
                    ? <button type="button" className="file-chip" onClick={() => onJump(s.message_seq!)}>#{s.message_seq}</button>
                    : <small>#{s.message_seq} </small>)}
                  {s.artifact_path && (onPreview
                    ? <button type="button" className="file-chip"
                        onClick={() => onPreview(resolveRoomFilePath(room, s.artifact_path!), null, null, s.artifact_path)}>
                        {t(language, 'preview')} · {s.artifact_path}
                      </button>
                    : <code>{s.artifact_path}</code>)}
                </div>
              </>}
          </div>)}
        </article>
      })}
      {!!wf.revisions?.length && <details className="board-item">
        <summary style={{ cursor: 'pointer' }}>
          {zh ? `修订记录（${wf.revisions.length}）` : `Revision history (${wf.revisions.length})`}
        </summary>
        <div className="stack" style={{ marginTop: 8 }}>
          {wf.revisions.map(rev => <div key={rev.id} className="task-card">
            <div className="toolbar">
              <small>
                v{rev.workflow_version} · {participant(rev.conv_id, members)} · {text[rev.phase]}
                {rev.verdict && ' · ' + text[rev.verdict]}
              </small>
              <small>{new Date(rev.submitted_at).toLocaleString(language)}</small>
            </div>
            {rev.hidden
              ? <small>{zh ? '🔒 盲审隐藏中' : '🔒 Hidden during blind phase'}</small>
              : <>
                {rev.content && <p style={{ whiteSpace: 'pre-wrap' }}>{rev.content}</p>}
                <div className="file-list">
                  {rev.message_seq && (onJump
                    ? <button type="button" className="file-chip" onClick={() => onJump(rev.message_seq!)}>#{rev.message_seq}</button>
                    : <small>#{rev.message_seq}</small>)}
                  {rev.artifact_path && (onPreview
                    ? <button type="button" className="file-chip"
                        onClick={() => onPreview(resolveRoomFilePath(room, rev.artifact_path!), null, null, rev.artifact_path)}>
                        {t(language, 'preview')} · {rev.artifact_path}
                      </button>
                    : <code>{rev.artifact_path}</code>)}
                </div>
              </>}
          </div>)}
        </div>
      </details>}
      {wf.status === 'active' && wf.phase !== 'completed' && <form className="task-column"
        onSubmit={e => {
          e.preventDefault()
          if (wf.phase === 'completed') return
          const seqNum = Number(currentDraft.messageSeq.trim())
          const body: WorkflowSubmit = {
            version: wf.version,
            phase: wf.phase,
            conv_id: activeActor,
            content: currentDraft.content.trim(),
            artifact_path: currentDraft.artifactPath.trim() || null,
            message_seq: seqNum > 0 ? seqNum : null,
            verdict: wf.phase === 'serial_consensus' ? (currentDraft.verdict as WorkflowSubmit['verdict']) : null,
            notify: !currentDraft.silent,
          }
          void write(() => api.submitWorkflow(slug, wf.id, body), body.content, draftKey)
        }}>
        {draftStale && <div className="board-item" role="status" style={{ borderColor: 'var(--warning)' }}>
          <small style={{ color: 'var(--warning)' }}>
            {zh
              ? `工作流已更新至 v${wf.version}，已保留你在 v${currentDraft.baseVersion} 时编辑的未提交草稿。`
              : `Workflow updated to v${wf.version}. Your unsent draft from v${currentDraft.baseVersion} was preserved.`}
          </small>
          <div className="file-list" style={{ marginTop: 6 }}>
            <button type="button" onClick={() => updateDraft({ baseVersion: wf.version })}>
              {zh ? '确认沿用草稿' : 'Keep draft'}
            </button>
            <button type="button" onClick={clearDraft}>{zh ? '清空草稿' : 'Discard draft'}</button>
          </div>
        </div>}
        {wf.phase === 'independent_analysis' ? <label>{zh ? '提交者' : 'Submitter'} <select required
          value={activeActor} onChange={e => setSubmitter(e.target.value)}>
          {wf.participants.map(id => <option key={id} value={id}>{participant(id, members)}</option>)}
        </select></label> : <label>{zh ? '评审结论' : 'Verdict'} <select required
          value={currentDraft.verdict} onChange={e => updateDraft({ verdict: e.target.value })}>
          <option value="" disabled>{zh ? '请选择' : 'Choose verdict'}</option>
          {verdicts.map(v => <option key={v} value={v}>{text[v]}</option>)}
        </select></label>}
        <label>{wf.current_turn ? (zh ? '更新共识（留空则保留）' : 'New consensus (blank keeps current)')
          : (zh ? '独立分析' : 'Independent analysis')}
          <textarea required={!wf.current_turn} value={currentDraft.content}
            onChange={e => updateDraft({ content: e.target.value })} />
        </label>
        <div className="fields">
          <label>{zh ? '产物文件（可选）' : 'Artifact path (optional)'}
            <input value={currentDraft.artifactPath} onChange={e => updateDraft({ artifactPath: e.target.value })} />
          </label>
          <label>{zh ? '引用结论消息 #（可选）' : 'Conclusion message # (optional)'}
            <input type="number" min={1} value={currentDraft.messageSeq}
              onChange={e => updateDraft({ messageSeq: e.target.value })} />
          </label>
        </div>
        <label><input type="checkbox" checked={currentDraft.silent}
          onChange={e => updateDraft({ silent: e.target.checked })} />
          {' '}{zh ? '静默提交（不发送交接或完成提醒）' : 'Silent submit (skip handoff/completion notification)'}</label>
        <div className="toolbar">
          <button className="primary" disabled={disabled}>{zh ? '提交' : 'Submit'}</button>
          <button type="button" disabled={disabled} onClick={() =>
            write(() => api.advanceWorkflow(slug, wf.id, { version: wf.version, notify: !currentDraft.silent }))}>
            {wf.current_turn ? (zh ? '跳到下一轮' : 'Skip turn') : (zh ? '进入共识阶段' : 'Advance to consensus')}
          </button>
        </div>
      </form>}
    </>}
  </section>
}

export default WorkflowPanel
