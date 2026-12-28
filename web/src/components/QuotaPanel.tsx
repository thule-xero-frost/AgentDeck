import { useEffect, useState } from 'react'
import { api } from '../api.ts'
import { activeQuotaProviders, filterQuotaGroups } from '../composerHelpers.ts'
import type { Language } from '../i18n.ts'
import type { Member, Quota } from '../types.ts'

function percent(value: unknown) {
  const data = value as Record<string, unknown> | undefined
  const remaining = data?.remaining_percentage ?? data?.remaining
  const used = typeof value === 'number' ? value :
    data?.used_percent ?? data?.used_percentage ?? data?.utilization ??
    (typeof remaining === 'number' ? 100 - remaining : null)
  return typeof used === 'number' && Number.isFinite(used) ? Math.round(Math.max(0, Math.min(100, used))) : null
}

function formatReset(value: unknown, language: Language): string | undefined {
  const data = value as Record<string, unknown> | undefined
  const raw = data?.resets_at ?? data?.reset_at ?? data?.reset_time
  if (typeof raw !== 'string' && typeof raw !== 'number') return undefined
  const date = typeof raw === 'number' ? new Date(raw > 1e12 ? raw : raw * 1000) : new Date(raw)
  if (Number.isNaN(date.getTime())) return undefined
  const formatted = date.toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  })
  return (language === 'zh' ? '重置时间：' : 'Resets: ') + formatted
}

function shortGroupLabel(base: string, groupName: string): string {
  const lower = groupName.toLowerCase()
  if (lower.includes('gemini')) return base + ' · Gemini'
  if (lower.includes('claude') || lower.includes('gpt')) return base + ' · Claude/GPT'
  return base + ' · ' + groupName
}

function GaugeRow({ name, limits, expanded, language, emptyHint }: {
  name: string; limits: Record<string, unknown>; expanded: boolean; language: Language; emptyHint?: string
}) {
  const fiveRaw = limits.five_hour ?? limits.primary ?? limits.session ?? limits
  const weekRaw = limits.seven_day ?? limits.secondary ?? limits.weekly
  const five = percent(fiveRaw)
  const week = percent(weekRaw)
  if (!expanded && five === null && week === null) return null
  const values = [five, week]
  const hints = [formatReset(fiveRaw, language), formatReset(weekRaw, language)]
  return <div className="gauge" title={five === null && week === null ? emptyHint : undefined}>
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
        title={hints[i] || emptyHint}
        style={{ color: i ? 'var(--success)' : 'var(--accent)' }}>
        {i ? language === 'zh' ? '本周' : 'Week' : '5h'} {v === null ? '—' : v + '%'}
      </small>)}</div>
    </div>
  </div>
}

function Gauge({ name, provider, quota, members, expanded, language, emptyHint }: {
  name: string; provider: keyof Quota; quota: Quota[keyof Quota]; members: Member[]; expanded: boolean; language: Language; emptyHint?: string
}) {
  const limits = (quota?.rate_limits ?? quota ?? {}) as Record<string, unknown>
  const rawGroups = Array.isArray(limits.groups) ? (limits.groups as Array<Record<string, unknown>>) : []
  const groups = provider === 'antigravity' ? filterQuotaGroups(rawGroups, members, expanded) : rawGroups
  if (groups.length >= 1) {
    return <>
      {groups.map((group, idx) => <GaugeRow
        key={String(group.name ?? idx)}
        name={shortGroupLabel(name, String(group.name ?? idx + 1))}
        limits={group}
        expanded={expanded}
        language={language}
        emptyHint={emptyHint}
      />)}
    </>
  }
  return <GaugeRow name={name} limits={limits} expanded={expanded} language={language} emptyHint={emptyHint} />
}

export function QuotaPanel({ language, members }: { language: Language; members: Member[] }) {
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
  const names: Record<keyof Quota, string> = { antigravity: 'Antigravity', codex: 'Codex', claude: 'Claude Code' }
  const hints: Record<keyof Quota, string> = {
    antigravity: zh ? '需安装并登录 agy CLI（agy usage --json）' : 'Install and sign in to agy CLI',
    codex: zh ? '自动读取本地 ~/.codex/sessions 额度事件' : 'Reads local ~/.codex/sessions token_count events',
    claude: zh ? '需安装 Claude Code Hook 或运行 report_usage.py 上报' : 'Reported by Claude Code hook or report_usage.py',
  }
  const joined = activeQuotaProviders(members)
  const visibleKeys: (keyof Quota)[] = expanded ? (['antigravity', 'codex', 'claude'] as const) : joined
  return <section>
    <div className="toolbar">
      <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)}
        title={zh ? '默认仅显示房间内已加入助手的平台额度；点击可展开查看全部' : 'Shows quotas for joined agents; click to toggle all'}>
        {zh ? '已用配额' : 'Quota used'} {expanded ? '−' : '+'}
      </button>
      <button disabled={loading} aria-label={zh ? '刷新配额' : 'Refresh quota'}
        onClick={() => setAttempt(attempt + 1)}>{loading ? '…' : '↻'}</button>
    </div>
    {failed && <small role="alert">{zh ? '配额不可用' : 'Quota unavailable'}</small>}
    {!expanded && !visibleKeys.length && !failed && (
      <small>{zh ? '加入助手后显示对应平台额度' : 'Join an agent to view its quota'}</small>
    )}
    {quota && visibleKeys.map(key =>
      <Gauge key={key} provider={key} name={names[key]} quota={quota[key]} members={members} emptyHint={hints[key]} {...{ expanded, language }} />)}
  </section>
}
