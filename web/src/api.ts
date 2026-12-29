import type * as T from './types.ts'
import type { AssertionOptions, RegistrationJSON, RegistrationOptions } from './webauthn.ts'

type Ok = { ok: boolean }
type Query = Record<string, string | number | boolean | undefined>
type Method = 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE'

export class ApiError extends Error {
  readonly status: number
  readonly detail?: unknown
  constructor(status: number, message: string, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

function segment(value: string) {
  if (!value || value === '.' || value === '..') throw new TypeError('Invalid path segment')
  return encodeURIComponent(value)
}

const room = (slug: string) => '/rooms/' + segment(slug)
const agent = (id: string) => '/agents/' + segment(id)
const workflow = (slug: string, id: number) => room(slug) + '/workflows/' + id

function url(path: string, query: Query = {}) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined) params.set(key, String(value))
  }
  return '/api' + path + (params.size ? '?' + params : '')
}

// Tokens are per-call only. Never forward a request containing proof across a redirect.
async function request(path: string, method: Method, body?: unknown, query?: Query, token?: string) {
  const headers = new Headers()
  if (token !== undefined) headers.set('X-Human-Unlock-Token', token)
  let payload: BodyInit | undefined
  if (body instanceof FormData) payload = body
  else if (body !== undefined) {
    headers.set('Content-Type', 'application/json')
    payload = JSON.stringify(body)
  }
  const response = await fetch(url(path, query), {
    method, headers, body: payload, credentials: 'omit', redirect: 'error', cache: 'no-store',
  })
  if (!response.ok) {
    // FastAPI validation details can include submitted secrets. Never echo the input.
    const error = await response.json().catch(() => null)
    const detail = error?.detail
    let message: unknown = detail
    if (Array.isArray(detail)) {
      message = detail.map((item: { loc?: unknown[]; msg?: unknown }) => {
        const msg = typeof item?.msg === 'string' ? item.msg : ''
        if (!msg) return ''
        const loc = Array.isArray(item?.loc)
          ? item.loc.filter(part => part !== 'body' && part !== 'query').map(String).join('.')
          : ''
        return loc ? `${loc}: ${msg}` : msg
      }).filter(Boolean).join(', ')
    } else if (detail && typeof detail === 'object' && 'message' in detail) {
      message = String((detail as { message?: unknown }).message ?? '')
    }
    throw new ApiError(
      response.status,
      typeof message === 'string' && message ? message : 'HTTP ' + response.status,
      detail,
    )
  }
  return response
}

async function json<R>(path: string, method: Method = 'GET', body?: unknown, query?: Query, token?: string): Promise<R> {
  return (await request(path, method, body, query, token)).json()
}
const get = <R>(path: string, query?: Query) => json<R>(path, 'GET', undefined, query)
const post = <R>(path: string, body?: unknown) => json<R>(path, 'POST', body)
const patch = <R>(path: string, body: unknown) => json<R>(path, 'PATCH', body)
const remove = <R = Ok>(path: string, body?: unknown) => json<R>(path, 'DELETE', body)

export const api = {
  health: () => get<T.Health>('/health'),
  authStatus: (token?: string) => json<T.AuthStatus>('/auth/status', 'GET', undefined, undefined, token),
  setupPassword: (password: string) => post<Ok>('/auth/setup-password', { password }),
  changePassword: (old_password: string, new_password: string) =>
    post<Ok>('/auth/change-password', { old_password, new_password }),
  challenge: () => post<AssertionOptions>('/auth/challenge'),
  registrationOptions: (password: string) => post<RegistrationOptions>('/auth/webauthn/register/options', { password }),
  verifyRegistration: (credential: RegistrationJSON, label?: string) =>
    post<{ credential_id: string }>('/auth/webauthn/register/verify', { credential, label }),
  deleteCredential: (id: string, proof: T.AuthProof) => remove('/auth/webauthn/credentials/' + segment(id), proof),
  unlock: (proof: T.AuthProof) => post<{ token: string }>('/auth/unlock', proof),
  lock: () => post<Ok>('/auth/lock'),
  setAuthMode: (mode: T.AuthMode, proof: T.AuthProof) =>
    post<{ auth_mode: T.AuthMode }>('/auth/mode', { mode, ...proof }),

  rooms: (include_archived?: boolean) => get<T.Room[]>('/rooms', { include_archived }),
  createRoom: (body: T.RoomCreate) => post<T.Room>('/rooms', body),
  room: (slug: string) => get<T.Room>(room(slug)),
  renameRoom: (slug: string, name: string, description?: string | null) =>
    patch<T.Room>(room(slug), { name, description }),
  archiveRoom: (slug: string) => remove<T.Room>(room(slug)),
  rule: (slug: string) => get<T.Rule>(room(slug) + '/rule'),
  setRule: (slug: string, content: string) => json<T.Rule>(room(slug) + '/rule', 'PUT', { content }),
  files: (slug: string) => get<T.FileItem[]>(room(slug) + '/files'),
  roomScope: (slug: string) => get<T.RoomScope>(room(slug) + '/scope'),
  reports: (slug: string) => get<T.FileItem[]>(room(slug) + '/reports'),
  exportUrl: (slug: string, format: 'md' | 'json' = 'md') => url(room(slug) + '/export', { format }),
  exportJson: (slug: string) => get<T.RoomExport>(room(slug) + '/export', { format: 'json' }),
  exportMarkdown: async (slug: string) =>
    (await request(room(slug) + '/export', 'GET', undefined, { format: 'md' })).text(),

  messages: (slug: string, query?: T.HistoryQuery) => get<T.Message[]>(room(slug) + '/messages', query),
  messageRange: (slug: string, from_seq: number, to_seq: number) =>
    get<T.Message[]>(room(slug) + '/messages/range', { from_seq, to_seq }),
  sendHuman: (slug: string, body: T.MessageInput, auth: T.AuthProof | string) =>
    typeof auth === 'string'
      ? json<T.Message[]>(room(slug) + '/messages/human', 'POST', body, undefined, auth)
      : post<T.Message[]>(room(slug) + '/messages/human', { ...body, ...auth }),
  sendAgent: (slug: string, body: T.MessageInput & T.AgentIdentity) =>
    post<T.Message>(room(slug) + '/messages/agent', body),
  pin: (slug: string, seq: number, pinned = true) =>
    json<T.Message>(room(slug) + '/messages/' + seq + '/pin', pinned ? 'POST' : 'DELETE'),
  retryDelivery: (slug: string, seq: number, conv_id?: string) =>
    post<T.MessageAck[]>(room(slug) + '/messages/' + seq + '/retry-delivery', conv_id ? { conv_id } : {}),
  turnLimits: (slug: string) => get<T.TurnLimit[]>(room(slug) + '/turn-limits'),
  resolveTurnLimit: (slug: string, body: { chain_key: string; action: 'continue' | 'stop'; extra_turns?: number }) =>
    post<T.TurnLimit & { ok: boolean; action: 'continue' | 'stop' }>(room(slug) + '/turn-limit/resolve', body),
  upload: (slug: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return post<T.FileItem>(room(slug) + '/upload', form)
  },
  search: (slug: string, q: string, page?: T.SearchQuery) =>
    get<T.SearchResult[]>(room(slug) + '/search', { q, ...page }),
  globalSearch: (q: string, page?: T.SearchQuery) => get<T.SearchResult[]>('/search', { q, ...page }),
  calendar: (slug?: string) => get<T.ActiveDay[]>((slug === undefined ? '' : room(slug)) + '/calendar'),

  members: (slug: string) => get<T.Member[]>(room(slug) + '/members'),
  join: (slug: string, body: T.AgentRegister) => post<T.Agent>(room(slug) + '/join', body),
  leave: (slug: string, conv_id: string) => post<Ok>(room(slug) + '/leave', { conv_id }),
  renameAgent: (body: T.AgentIdentity) => post<T.Agent>('/agents/rename', body),
  rebindAgent: (old_conv_id: string, new_conv_id: string, platform_session_ref?: string | null) =>
    post<T.Agent>('/agents/rebind', { old_conv_id, new_conv_id, platform_session_ref }),
  agentStatus: (conv_id: string, status: string, context?: Partial<T.ContextUsage>) =>
    post<T.Agent>('/agents/status', { conv_id, status, ...context }),
  agentContext: (conv_id: string, context: Partial<T.ContextUsage>) =>
    post<T.Agent>('/agents/context', { conv_id, ...context }),
  unread: (id: string, room?: string, limit?: number, order?: 'latest' | 'oldest') =>
    get<T.Unread>(agent(id) + '/unread', { room, limit, order }),
  ack: (id: string, seq: number, room?: string, conv_id?: string) =>
    post<Ok & { last_read_seq: number }>(agent(id) + '/ack', { seq, room, conv_id }),
  pending: (id: string) => get<T.PendingMessage[]>(agent(id) + '/pending'),
  delivered: (conv_id: string, seq: number) => post<Ok & { delivered: number }>('/wake/delivered', { conv_id, seq }),
  watch: (id: string, timeout?: number) => get<{ pending: T.PendingMessage[] }>(agent(id) + '/watch', { timeout }),

  board: (slug: string) => get<T.BoardItem[]>(room(slug) + '/board'),
  putBoard: (slug: string, key: string, body: T.BoardWrite) =>
    json<T.BoardItem>(room(slug) + '/board/' + segment(key), 'PUT', body),
  deleteBoard: (slug: string, key: string) => remove(room(slug) + '/board/' + segment(key)),
  tasks: (slug: string, query?: { status?: T.TaskStatus; assignee?: string }) =>
    get<T.Task[]>(room(slug) + '/tasks', query),
  createTask: (slug: string, body: T.TaskCreate) => post<T.Task>(room(slug) + '/tasks', body),
  claimTask: (slug: string, id: number, body?: T.TaskClaim) =>
    post<T.Task>(room(slug) + '/tasks/' + id + '/claim', body ?? {}),
  updateTask: (slug: string, id: number, body: T.TaskPatch) => patch<T.Task>(room(slug) + '/tasks/' + id, body),
  deleteTask: (slug: string, id: number) => remove(room(slug) + '/tasks/' + id),
  workflows: (slug: string) => get<T.Workflow[]>(room(slug) + '/workflows'),
  createWorkflow: (slug: string, body: T.WorkflowCreate) => post<T.Workflow>(room(slug) + '/workflows', body),
  workflow: (slug: string, id: number) => get<T.Workflow>(workflow(slug, id)),
  updateWorkflow: (slug: string, id: number, body: T.WorkflowPatch) => patch<T.Workflow>(workflow(slug, id), body),
  submitWorkflow: (slug: string, id: number, body: T.WorkflowSubmit) =>
    post<T.Workflow>(workflow(slug, id) + '/submit', body),
  advanceWorkflow: (slug: string, id: number, body: T.WorkflowAdvance) =>
    post<T.Workflow>(workflow(slug, id) + '/advance', body),

  alarms: (state?: string) => get<T.Alarm[]>('/alarms', { state }),
  roomAlarms: (slug: string, state?: string) => get<T.Alarm[]>(room(slug) + '/alarms', { state }),
  createAlarm: (slug: string, body: T.AlarmCreate) => post<T.Alarm>(room(slug) + '/alarms', body),
  updateAlarm: (id: number, body: T.AlarmPatch) => patch<T.Alarm>('/alarms/' + id, body),
  deleteAlarm: (id: number) => remove('/alarms/' + id),
  alarmRuns: (id: number) => get<T.AlarmRun[]>('/alarms/' + id + '/runs'),
  signal: (slug: string, body: T.Signal) => post<T.TriggerResult>(room(slug) + '/signals', body),
  triggerAlarm: (slug: string, body: T.Signal) => post<T.TriggerResult>(room(slug) + '/alarms/trigger', body),
  alerts: (include_read?: boolean) => get<T.Alert[]>('/alerts', { include_read }),
  dismissAlert: (id: number) => post<Ok>('/alerts/' + id + '/dismiss'),
  dismissAll: () => post<Ok & { dismissed: number }>('/alerts/dismiss-all'),

  rawUrl: (path: string) => url('/files/raw', { path }),
  raw: async (path: string) => (await request('/files/raw', 'GET', undefined, { path })).blob(),
  fileContent: (path: string) => get<T.FileContent>('/files/content', { path }),
  reveal: (body: T.FileRequest) => post<Ok>('/files/reveal', body),
  open: (body: T.FileRequest) => post<Ok>('/files/open', body),
  openWith: (body: T.FileRequest) => post<Ok>('/files/open-with', body),
  openIde: (body: T.FileRequest) => post<Ok>('/files/open-ide', body),
  quota: (refresh?: boolean) => get<T.Quota>('/quota', { refresh }),
  claudeQuota: (body: T.ClaudeQuota) => post<T.ClaudeQuota>('/quota/claude', body),
  settings: () => get<T.Settings>('/settings'),
  updateSettings: (body: T.SettingsUpdate) => patch<T.Settings>('/settings', body),
  doctor: () => get<T.Doctor>('/doctor'),
  hookStatus: (target?: T.HookTarget, path?: string) => get<T.HookStatus>('/hooks/status', { target, path }),
  installHooks: (body: T.HookChange) => post<T.HookResult>('/hooks/install', body),
  mcpConfig: () => get<T.McpConfig>('/mcp/config'),
  updateStatus: () => get<T.UpdateStatus>('/update/status'),
  checkUpdates: (force = true) => post<T.UpdateStatus>('/update/check', { force }),
  applyUpdate: (auto_restart = true) => post<T.UpdateStatus>('/update/apply', { auto_restart }),
  restartServer: () => post<T.UpdateRestartResponse>('/update/restart'),
}

export function connectEvents(
  onEvent: (event: T.ServerEvent) => void,
  room?: string,
  onError?: (event: Event) => void,
  onOpen?: (event: Event) => void,
) {
  const source = new EventSource(url('/events', { room }))
  source.onopen = onOpen ?? null
  source.onmessage = event => {
    let data: unknown
    try {
      data = JSON.parse(event.data)
    } catch {
      onError?.(event)
      return
    }
    if (data && typeof data === 'object' && 'type' in data && typeof data.type === 'string') {
      onEvent(data as T.ServerEvent)
    } else onError?.(event)
  }
  source.onerror = onError ?? null
  return () => source.close()
}
