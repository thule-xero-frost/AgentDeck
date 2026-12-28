import type { AuthMode, Member, Quota } from './types.ts'

export function mentionAt(text: string, caret: number) {
  if (caret < 0 || caret > text.length) return null
  const match = /(?<![\p{L}\p{N}_@./\\+-])@([A-Za-z][\w-]{0,63}|)$/u.exec(text.slice(0, caret))
  if (!match) return null
  const end = caret + /^[\w-]*/.exec(text.slice(caret))![0].length
  if (/^(?:[\p{L}\p{N}@/]|\.[\p{L}\p{N}])/u.test(text.slice(end))) return null
  return { start: match.index, end, query: match[1] }
}

export function filterMentions(handles: readonly string[], query: string) {
  const prefix = query.toLowerCase()
  const seen = new Set<string>()
  return handles.filter(handle => {
    const key = handle.toLowerCase()
    if (seen.has(key) || !key.startsWith(prefix) || !/^[A-Za-z][\w-]{0,63}$/.test(handle)) return false
    seen.add(key)
    return true
  })
}

export function insertMention(text: string, caret: number, handle: string) {
  const match = mentionAt(text, caret)
  if (!match || !filterMentions([handle], '').length) return { text, caret }
  const suffix = text.slice(match.end)
  const prefix = text.slice(0, match.start) + '@' + handle
  const space = /^[\s.,!?;:，。！？、)]/.test(suffix) ? '' : ' '
  return { text: prefix + space + suffix, caret: prefix.length + (space || suffix.startsWith(' ') ? 1 : 0) }
}

export const commands = ['board', 'task', 'alarm', 'workflow', 'pin', 'export', 'clear'] as const

export function parseSlash(text: string) {
  const match = /^\/([a-z]+)(?:[ \t]+(.*))?$/i.exec(text.trim())
  const command = commands.find(name => name === match?.[1].toLowerCase())
  return command && match ? { command, args: match[2]?.trim() ?? '' } : null
}

export type Unlock = { token: string; expiresAt: number } | null
type Action = { type: 'unlock'; token: string; minutes: number } |
  { type: 'lock' | 'passwordChanged' | 'tick' }

export function transitionUnlock(current: Unlock, action: Action, mode: AuthMode, now: number): Unlock {
  if (mode !== 'session_unlock' || !Number.isFinite(now)) return null
  if (action.type === 'tick') return current && now < current.expiresAt ? current : null
  if (action.type !== 'unlock' || !action.token || action.minutes <= 0) return null
  const expiresAt = now + action.minutes * 60000
  return Number.isFinite(expiresAt) ? { token: action.token, expiresAt } : null
}

export type QuotaProvider = keyof Quota

export function quotaProviderForMember(member: Pick<Member, 'platform' | 'provider'>): QuotaProvider | null {
  const raw = (member.platform || member.provider || '').trim().toLowerCase()
  if (raw === 'antigravity' || raw === 'agy' || raw === 'gemini') return 'antigravity'
  if (raw === 'codex' || raw === 'openai') return 'codex'
  if (raw === 'claude' || raw === 'anthropic') return 'claude'
  return null
}

export function activeQuotaProviders(members: readonly Pick<Member, 'platform' | 'provider'>[]): QuotaProvider[] {
  const seen = new Set<QuotaProvider>()
  for (const member of members) {
    const provider = quotaProviderForMember(member)
    if (provider) seen.add(provider)
  }
  return (['antigravity', 'codex', 'claude'] as const).filter(key => seen.has(key))
}

const THIRD_PARTY_MODEL_RE = /\b(claude|opus|sonnet|haiku|gpt|o1|o3|o4)\b/i
const GEMINI_MODEL_RE = /\b(gemini|neon|carbon|hydrogen|helium|orchestrator|agy|antigravity)\b/i

export function filterQuotaGroups<T extends Record<string, unknown>>(
  groups: readonly T[],
  members: readonly Pick<Member, 'platform' | 'provider' | 'model' | 'handle'>[],
  expanded: boolean,
): T[] {
  if (expanded || groups.length <= 1) return [...groups]
  const agyMembers = members.filter(m => quotaProviderForMember(m) === 'antigravity')
  if (!agyMembers.length) return []
  let wantsGemini = false
  let wantsThirdParty = false
  for (const member of agyMembers) {
    const hint = (member.model || '').trim() || (member.handle || '').trim()
    if (THIRD_PARTY_MODEL_RE.test(hint)) wantsThirdParty = true
    else if (GEMINI_MODEL_RE.test(hint)) wantsGemini = true
    else wantsGemini = true
  }
  const filtered = groups.filter(group => {
    const lower = String(group.name ?? '').toLowerCase()
    const isThirdParty = lower.includes('claude') || lower.includes('gpt')
    const isGemini = lower.includes('gemini')
    if (isThirdParty) return wantsThirdParty
    if (isGemini) return wantsGemini
    return true
  })
  return filtered.length ? filtered : [groups[0]]
}
