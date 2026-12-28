import { useId, useState } from 'react'
import { api } from '../api.ts'
import { t, type Language } from '../i18n.ts'
import type { Alarm, AlarmCreate } from '../types.ts'
import { PanelStatus, useRoomList, type RoomPanelProps } from './BoardBar.tsx'

const schedules = ['once', 'interval', 'daily', 'event'] as const
const targets = ['room', 'human', 'agent', 'all'] as const
const labels = {
  zh: {
    once: '单次', interval: '固定间隔', daily: '每天', event: '事件信号',
    room: '房间', human: '人类用户', agent: '助手', all: '所有人',
    active: '生效中', paused: '已暂停', cancelled: '已取消', missed: '已错过', completed: '已完成',
    pending: '待发送', sending: '发送中', fired: '已触发', local: '本地时间',
  },
  en: {
    once: 'Once', interval: 'Interval', daily: 'Daily', event: 'Event signal',
    room: 'Room', human: 'Human', agent: 'Agent', all: 'Everyone',
    active: 'Active', paused: 'Paused', cancelled: 'Cancelled', missed: 'Missed', completed: 'Completed',
    pending: 'Pending', sending: 'Sending', fired: 'Fired', local: 'Local time',
  },
}

const zones = Intl.supportedValuesOf?.('timeZone') ?? [Intl.DateTimeFormat().resolvedOptions().timeZone]
function timestamp(value: string, zone: string, language: Language) {
  try {
    return new Date(value).toLocaleString(language, { timeZone: zone === 'local' ? undefined : zone })
  } catch {
    return value
  }
}

function AlarmForm({ language, defaultTimezone, busy, save }: {
  language: Language; defaultTimezone: string; busy: boolean; save: (body: AlarmCreate) => void
}) {
  const zh = language === 'zh'
  const text = labels[language]
  const [kind, setKind] = useState<Alarm['schedule_kind']>('once')
  const [target, setTarget] = useState<Alarm['target_kind']>('room')
  const [relative, setRelative] = useState(false)
  const [content, setContent] = useState('')
  const [name, setName] = useState('')
  return <form className="task-column" onSubmit={e => {
    e.preventDefault()
    const data = new FormData(e.currentTarget)
    const value = (key: string) => String(data.get(key) ?? '').trim()
    const body: AlarmCreate = {
      content: content.trim(), schedule_kind: kind, tz_name: value('zone'), target_kind: target,
    }
    if (target === 'agent') body.target_handle = value('agent').replace(/^@/, '')
    if (kind !== 'event' && name.trim()) body.name = name.trim()
    if (kind === 'once') {
      if (relative) body.after_seconds = Number(value('delay'))
      // Send the wall time intact. The scheduler applies the selected timezone.
      else body.at = value('at')
    } else if (kind === 'interval') body.every_seconds = Number(value('period'))
    else if (kind === 'daily') body.daily_time = value('clock')
    else {
      body.event = name.trim()
      if (value('timeout')) body.timeout_seconds = Number(value('timeout'))
    }
    if (value('count')) body.count = Number(value('count'))
    save(body)
  }}>
    <label>{zh ? '计划' : 'Schedule'} <select value={kind}
      onChange={e => setKind(e.target.value as Alarm['schedule_kind'])}>
      {schedules.map(s => <option key={s} value={s}>{text[s]}</option>)}
    </select></label>
    <label>{kind === 'event' ? (zh ? '事件名称' : 'Event name') : (zh ? '名称' : 'Name')}
      <input maxLength={256} value={name} required={kind === 'event'} onChange={e => setName(e.target.value)} />
    </label>
    <label>{zh ? '提醒内容' : 'Reminder'} <textarea required maxLength={4000}
      value={content} onChange={e => setContent(e.target.value)} /></label>
    <div className="file-list">
      <label>{zh ? '接收者' : 'Target'} <select value={target} onChange={e => setTarget(e.target.value as Alarm['target_kind'])}>
        {targets.map(s => <option key={s} value={s}>{text[s]}</option>)}
      </select></label>
      {target === 'agent' && <label>{zh ? '助手账号' : 'Agent handle'} <input name="agent" required
        pattern="@?[A-Za-z][A-Za-z0-9_\-]{0,63}" /></label>}
      <label>{zh ? '时区' : 'Time zone'} <select name="zone" defaultValue={defaultTimezone}>
        {[...new Set(['local', 'UTC', defaultTimezone, ...zones])].map(zone =>
          <option key={zone} value={zone}>{zone === 'local' ? text.local : zone}</option>)}
      </select></label>
    </div>
    {kind === 'once' && <>
      <label><input type="checkbox" checked={relative} onChange={e => setRelative(e.target.checked)} />
        {zh ? '使用延迟时间' : 'Use delay'}</label>
      {relative ? <label>{zh ? '延迟秒数' : 'Delay in seconds'} <input type="number" name="delay" min={1} required /></label>
        : <label>{zh ? '日期和时间' : 'Date and time'} <input type="datetime-local" required name="at" /></label>}
    </>}
    {kind === 'interval' && <label>{zh ? '间隔秒数' : 'Interval in seconds'}
      <input name="period" type="number" min={1} defaultValue={60} required /></label>}
    {kind === 'daily' && <label>{zh ? '每天时间' : 'Daily time'} <input name="clock" type="time" required /></label>}
    {kind === 'event' && <label>{zh ? '超时秒数（可选）' : 'Timeout in seconds (optional)'}
      <input type="number" name="timeout" min={1} /></label>}
    {kind !== 'once' && <label>{zh ? '触发次数（可选）' : 'Run count (optional)'}
      <input type="number" name="count" min={1} /></label>}
    <button className="primary" disabled={busy || !content.trim() || (kind === 'event' && !name.trim())}>
      {zh ? '创建提醒' : 'Create alarm'}
    </button>
  </form>
}

const loadRuns = (id: string) => api.alarmRuns(Number(id))
function RunHistory({ alarm, language }: { alarm: Alarm; language: Language }) {
  const runs = useRoomList(String(alarm.id), loadRuns)
  return <div>
    <PanelStatus language={language} {...runs} />
    {!runs.loading && !runs.failed && !runs.items.length && <small>{language === 'zh' ? '暂无记录' : 'No runs yet'}</small>}
    {runs.items.map(run => <p key={run.id}>
      <small>{labels[language][run.state]} · {timestamp(run.fired_at ?? run.scheduled_at, alarm.tz_name, language)}
        {run.message_seq && ' #' + run.message_seq}</small>
    </p>)}
  </div>
}

interface AlarmsPanelProps extends RoomPanelProps { defaultTimezone?: string }

export function AlarmsPanel(props: AlarmsPanelProps) {
  return <Alarms key={props.room.slug} {...props} />
}

function Alarms({ room: { slug }, language, refreshKey, defaultTimezone = 'local' }: AlarmsPanelProps) {
  const list = useRoomList(slug, api.roomAlarms, refreshKey)
  const [creating, setCreating] = useState(false)
  const [signal, setSignal] = useState('')
  const [triggered, setTriggered] = useState<number>()
  const [history, setHistory] = useState(false)
  const [expanded, setExpanded] = useState<number>()
  const events = useId()
  const zh = language === 'zh'
  const text = labels[language]
  const active = list.items.filter(a => a.state === 'active' || a.state === 'paused')
  const past = list.items.filter(a => a.state !== 'active' && a.state !== 'paused')
  const visible = history ? past : active
  return <section style={{ display: 'grid', gap: 12 }}>
    <header className="toolbar">
      <h2>{t(language, 'alarms')}</h2>
      <div className="file-list">
        <button type="button" disabled={list.busy || list.loading} onClick={list.reload}>{zh ? '刷新' : 'Refresh'}</button>
        <button type="button" disabled={list.busy} onClick={() => setCreating(!creating)}>
          {creating ? t(language, 'close') : zh ? '新提醒' : 'New alarm'}
        </button>
      </div>
    </header>
    <PanelStatus language={language} {...list} />
    {creating && <AlarmForm language={language} defaultTimezone={defaultTimezone} busy={list.busy}
      save={body => list.change(() => api.createAlarm(slug, body), () => { setCreating(false); setHistory(false) })} />}
    <form className="file-list" onSubmit={e => {
      e.preventDefault()
      setTriggered(undefined)
      void list.change(async () => {
        const result = await api.signal(slug, { name: signal.trim() })
        setTriggered(result.triggered)
      })
    }}>
      <label>{zh ? '事件名称' : 'Event name'} <input required list={events} maxLength={256} value={signal}
        onChange={e => { setSignal(e.target.value); setTriggered(undefined) }} /></label>
      <datalist id={events}>
        {[...new Set(active.filter(a => a.schedule_kind === 'event' && a.state === 'active').map(a => a.name))]
          .map(name => name && <option key={name} value={name} />)}
      </datalist>
      <button disabled={list.busy || !signal.trim()}>{zh ? '发送信号' : 'Fire signal'}</button>
      {triggered !== undefined && <small role="status">{zh ? '已触发 ' : 'Triggered '}{triggered}</small>}
    </form>
    <div className="segmented">
      <button type="button" aria-pressed={!history} onClick={() => setHistory(false)}>
        {zh ? '当前' : 'Current'} · {active.length}
      </button>
      <button type="button" aria-pressed={history} onClick={() => setHistory(true)}>
        {zh ? '历史' : 'History'} · {past.length}
      </button>
    </div>
    {!list.loading && !list.failed && !visible.length && <small>{zh ? '暂无提醒' : 'No alarms'}</small>}
    {visible.slice().reverse().map(a => <article key={a.id} className="board-item" style={{ display: 'grid', gap: 6 }}>
      <div className="toolbar">
        <strong>{a.name || '#' + a.id} · {text[a.schedule_kind]}</strong>
        <small>{text[a.state]}</small>
      </div>
      <p>{a.content}</p>
      <small>{a.target_handle ? '@' + a.target_handle : text[a.target_kind]}
        {a.period && ' · ' + a.period + (zh ? ' 秒' : ' s')}
        {a.schedule_kind === 'daily' && ' · ' + a.local_spec}
        {a.remaining !== null && (zh ? ' · 剩余 ' : ' · Remaining ') + a.remaining}
      </small>
      <small>
        {!history && a.next_run_at && <>
          {a.schedule_kind === 'event' ? (zh ? '超时 ' : 'Timeout ') : (zh ? '下次 ' : 'Next ')}
          <time dateTime={a.next_run_at}>{timestamp(a.next_run_at, a.tz_name, language)}</time> · </>
        }
        {a.tz_name === 'local' ? text.local : a.tz_name}
      </small>
      <div className="file-list">
        <button type="button" aria-expanded={expanded === a.id}
          onClick={() => setExpanded(expanded === a.id ? undefined : a.id)}>{zh ? '运行记录' : 'Run history'}</button>
        {!history && <button type="button" disabled={list.busy} onClick={() => {
          if (window.confirm(zh ? '取消此提醒？' : 'Cancel this alarm?'))
            void list.change(() => api.updateAlarm(a.id, { state: 'cancelled' }))
        }}>{zh ? '取消提醒' : 'Cancel alarm'}</button>}
      </div>
      {expanded === a.id && <RunHistory key={a.updated_at} alarm={a} language={language} />}
    </article>)}
  </section>
}

export default AlarmsPanel
