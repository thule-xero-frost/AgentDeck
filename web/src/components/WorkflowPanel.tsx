import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { AgentIdentity, Workflow, WorkflowSubmit } from '../types.ts'
import { PanelStatus, type RoomPanelProps } from './BoardBar.tsx'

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

interface WorkflowPanelProps extends RoomPanelProps {
  members?: People
  onChange?: (workflow: Workflow) => void
}

export function WorkflowPanel(props: WorkflowPanelProps) {
  return <Runner key={props.room.slug} {...props} />
}

function Runner({ room: { slug }, language, members = [], refreshKey, onChange }: WorkflowPanelProps) {
  const zh = language === 'zh'
  const text = labels[language]
  const [workflow, setWorkflow] = useState<Workflow | null>()
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [unsent, setUnsent] = useState('')
  const [goal, setGoal] = useState('')
  const [participants, setParticipants] = useState('')
  const [restarting, setRestarting] = useState(false)
  const ids = participants.trim().split(/[\s,，]+/).filter(Boolean)
  const request = useRef(0)
  const mounted = useRef(false)
  const reload = useCallback(async () => {
    const id = ++request.current
    setLoading(true)
    setFailed(false)
    try {
      const [latest] = await api.workflows(slug)
      if (request.current === id) setWorkflow(current =>
        current && latest && current.version > latest.version ? current : latest ?? null)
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

  async function write(action: () => Promise<Workflow>, draft = '') {
    setBusy(true)
    setConflict(false)
    setFailed(false)
    try {
      const next = await action()
      if (!mounted.current) return
      setWorkflow(current => current && current.version > next.version ? current : next)
      onChange?.(next)
    } catch (error) {
      if (!mounted.current) return
      if (error instanceof ApiError && error.status === 409) {
        // Do not replay a submission on a different turn.
        setConflict(true)
        if (draft) setUnsent(draft)
        await reload()
      } else setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  const disabled = loading || busy
  const wf = workflow
  const canStartNew = wf === null || (wf !== undefined && (wf.phase === 'completed' || wf.status === 'cancelled'))
  return <section style={{ display: 'grid', gap: 12 }}>
    <header className="toolbar">
      <h2>{t(language, 'workflows')}</h2>
      <div className="file-list">
        {wf && canStartNew && !restarting && <button type="button" className="primary" disabled={disabled}
          onClick={() => setRestarting(true)}>{zh ? '发起新工作流' : 'New workflow'}</button>}
        <button type="button" disabled={disabled} onClick={reload}>{zh ? '刷新' : 'Refresh'}</button>
      </div>
    </header>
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
    <PanelStatus language={language} loading={loading} failed={failed} reload={reload} />
    {(wf === null || restarting) && <form className="task-column" onSubmit={e => {
      e.preventDefault()
      const data = new FormData(e.currentTarget)
      void write(async () => {
        const created = await api.createWorkflow(slug, {
          goal: goal.trim(), participants: ids, title: String(data.get('title')).trim(),
          target_passes: Number(data.get('passes')), consensus_file: String(data.get('file')).trim() || null,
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
      <button className="primary" disabled={disabled || !goal.trim() || !ids.length || new Set(ids).size !== ids.length}>
        {zh ? '启动工作流' : 'Start workflow'}
      </button>
    </form>}
    {wf && <>
      <WorkflowBanner workflow={wf} language={language} members={members} />
      {wf.title && <p>{wf.goal}</p>}
      <ol className="stepper">{phases.map((phase, i) =>
        <li key={phase} aria-current={wf.phase === phase ? 'step' : undefined}
          data-complete={i < phases.indexOf(wf.phase)}>{text[phase]}</li>)}</ol>
      {wf.consensus_file && <code>{wf.consensus_file}</code>}
      {wf.consensus && <section className="board-item">
        <h3>{zh ? '当前共识' : 'Current consensus'}</h3>
        <p style={{ whiteSpace: 'pre-wrap' }}>{wf.consensus}</p>
      </section>}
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
            <p style={{ whiteSpace: 'pre-wrap' }}>{s.content}</p>
            {s.message_seq && <small>#{s.message_seq} </small>}{s.artifact_path && <code>{s.artifact_path}</code>}
          </div>)}
        </article>
      })}
      {wf.status === 'active' && wf.phase !== 'completed' && <form key={wf.version} className="task-column"
        onSubmit={e => {
          e.preventDefault()
          if (wf.phase === 'completed') return
          const data = new FormData(e.currentTarget)
          const body: WorkflowSubmit = {
            version: wf.version, phase: wf.phase, conv_id: wf.current_turn ?? String(data.get('member')),
            content: String(data.get('content')).trim(),
            verdict: data.get('verdict') as WorkflowSubmit['verdict'],
          }
          void write(() => api.submitWorkflow(slug, wf.id, body), body.content)
        }}>
        {wf.phase === 'independent_analysis' ? <label>{zh ? '提交者' : 'Submitter'} <select name="member" required
          defaultValue={wf.participants.find(id => !wf.submissions.some(s => s.conv_id === id))}>
          {wf.participants.map(id => <option key={id} value={id}>{participant(id, members)}</option>)}
        </select></label> : <label>{zh ? '评审结论' : 'Verdict'} <select name="verdict" required defaultValue="">
          <option value="" disabled>{zh ? '请选择' : 'Choose verdict'}</option>
          {verdicts.map(v => <option key={v} value={v}>{text[v]}</option>)}
        </select></label>}
        <label>{wf.current_turn ? (zh ? '更新共识（留空则保留）' : 'New consensus (blank keeps current)')
          : (zh ? '独立分析' : 'Independent analysis')}
          <textarea name="content" required={!wf.current_turn} />
        </label>
        <div className="toolbar">
          <button className="primary" disabled={disabled}>{zh ? '提交' : 'Submit'}</button>
          <button type="button" disabled={disabled} onClick={() =>
            write(() => api.advanceWorkflow(slug, wf.id, { version: wf.version }))}>
            {wf.current_turn ? (zh ? '跳到下一轮' : 'Skip turn') : (zh ? '进入共识阶段' : 'Advance to consensus')}
          </button>
        </div>
      </form>}
    </>}
  </section>
}

export default WorkflowPanel
