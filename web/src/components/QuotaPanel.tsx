import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import type { Language } from '../i18n.ts'
import type { Quota } from '../types.ts'

function percent(value: unknown) {
  const data = value as Record<string, unknown> | undefined
  const remaining = data?.remaining_percentage ?? data?.remaining
  const used = typeof value === 'number' ? value :
    data?.used_percent ?? data?.used_percentage ?? data?.utilization ??
    (typeof remaining === 'number' ? 100 - remaining : null)
  return typeof used === 'number' && Number.isFinite(used) ? Math.round(Math.max(0, Math.min(100, used))) : null
}

function Gauge({ name, quota, expanded, language }: {
  name: string; quota: Quota[keyof Quota]; expanded: boolean; language: Language
}) {
  const limits = (quota?.rate_limits ?? quota ?? {}) as Record<string, unknown>
  const five = percent(limits.five_hour ?? limits.primary ?? limits.session ?? limits)
  const week = percent(limits.seven_day ?? limits.secondary ?? limits.weekly)
  if (!expanded && five === null && week === null) return null
  const values = [five, week]
  return <div className="gauge">
    <svg width="46" height="46" viewBox="0 0 48 48" aria-hidden="true" fill="none" strokeWidth="5">
      {values.map((value, i) => {
        const d = i ? 'M43 27 A19 19 0 0 1 5 27' : 'M5 21 A19 19 0 0 1 43 21'
        return <g key={i}>
          <path d={d} stroke="var(--edge)" />
          {value !== null && <path d={d} pathLength="100" strokeDasharray={value + ' 100'}
            stroke={value >= 90 ? 'var(--danger)' : i ? 'var(--success)' : 'var(--accent)'} />}
        </g>
      })}
    </svg>
    <div><strong>{name}</strong>
      <div className="file-list">{values.map((v, i) => <small key={i} className="metric"
        style={{ color: i ? 'var(--success)' : 'var(--accent)' }}>
        {i ? language === 'zh' ? '本周' : 'Week' : '5h'} {v === null ? '—' : v + '%'}
      </small>)}</div>
    </div>
  </div>
}

export function QuotaPanel({ language }: { language: Language }) {
  const zh = language === 'zh'
  const [quota, setQuota] = useState<Quota>()
  const [expanded, setExpanded] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let active = true
    setLoading(true)
    setFailed(false)
    api.quota(attempt > 0).then(data => { if (active) setQuota(data) })
      .catch(() => { if (active) setFailed(true) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [attempt])
  const names = { antigravity: 'Antigravity', codex: 'Codex', claude: 'Claude' }
  return <section>
    <div className="toolbar">
      <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {zh ? '已用配额' : 'Quota used'} {expanded ? '−' : '+'}
      </button>
      <button disabled={loading} aria-label={zh ? '刷新配额' : 'Refresh quota'}
        onClick={() => setAttempt(attempt + 1)}>{loading ? '…' : '↻'}</button>
    </div>
    {failed && <small role="alert">{zh ? '配额不可用' : 'Quota unavailable'}</small>}
    {quota && (Object.keys(names) as (keyof Quota)[]).map(key =>
      <Gauge key={key} name={names[key]} quota={quota[key]} {...{ expanded, language }} />)}
  </section>
}
