import type { Message, MessageAck, Room, ServerEvent, UpdateState, UpdateStatus, Workflow } from './types.ts'

export function resolveRoomFilePath(room: Pick<Room, 'slug' | 'collab_dir'>, rawPath: string): string {
  const trimmed = rawPath.trim()
  if (!trimmed || /^(?:[a-z]:[\\/]|[\\/]|~\/|file:\/\/)/i.test(trimmed)) return trimmed
  const root = room.collab_dir || 'rooms\\' + room.slug
  const separator = root.startsWith('/') ? '/' : '\\'
  return root.replace(/[\\/]+$/, '') + separator + trimmed.replace(/[\\/]/g, separator)
}

export function formatWorkflowHash(slug: string, wfId: number): string {
  return '#room/' + encodeURIComponent(slug) + '/workflow/' + wfId
}

export function parseWorkflowHash(hash: string): { slug?: string; wfId: number } | null {
  const scoped = /^#room\/([^/]+)\/workflow\/([1-9]\d*)$/.exec(hash)
  if (scoped) {
    try {
      return { slug: decodeURIComponent(scoped[1]), wfId: Number(scoped[2]) }
    } catch {
      return null
    }
  }
  const legacy = /^#workflow-([1-9]\d*)$/.exec(hash)
  if (legacy) return { wfId: Number(legacy[1]) }
  return null
}

export interface TaskFormDraft {
  title: string
  description: string
  status: string
  priority: string
  assigneeSel: string
  seq: string
  filePath: string
  due: string
  order: string
}

export function rebaseTaskDraft(
  current: TaskFormDraft,
  initial: TaskFormDraft,
  latest: TaskFormDraft,
): TaskFormDraft {
  // Keep only fields the user actually edited; adopt latest server values for all untouched fields.
  return {
    title: current.title !== initial.title ? current.title : latest.title,
    description: current.description !== initial.description ? current.description : latest.description,
    status: current.status !== initial.status ? current.status : latest.status,
    priority: current.priority !== initial.priority ? current.priority : latest.priority,
    assigneeSel: current.assigneeSel !== initial.assigneeSel ? current.assigneeSel : latest.assigneeSel,
    seq: current.seq !== initial.seq ? current.seq : latest.seq,
    filePath: current.filePath !== initial.filePath ? current.filePath : latest.filePath,
    due: current.due !== initial.due ? current.due : latest.due,
    order: current.order !== initial.order ? current.order : latest.order,
  }
}

export function mergeMessages(existing: Message[], incoming: Message[]): Message[] {
  const bySeq = new Map(existing.map(m => [m.seq, m]))
  for (const item of incoming) bySeq.set(item.seq, item)
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq)
}

export function applyAckUpdates(
  messages: Message[],
  updates: readonly { seq: number; acks: MessageAck[] }[],
): Message[] {
  if (!updates.length || !messages.length) return messages
  const bySeq = new Map(updates.map(u => [u.seq, u.acks]))
  let changed = false
  const next = messages.map(m => {
    const acks = bySeq.get(m.seq)
    if (!acks) return m
    changed = true
    return { ...m, acks }
  })
  return changed ? next : messages
}

export function selectWorkflow(
  list: readonly Workflow[],
  preferredId?: number | null,
  current?: Workflow | null,
): Workflow | null {
  if (!list.length) return null
  const picked =
    (preferredId != null ? list.find(w => w.id === preferredId) : undefined) ??
    list.find(w => (w.status === 'active' || w.status === 'paused') && w.phase !== 'completed') ??
    list[0]
  if (!picked) return null
  if (current && current.id === picked.id && current.version > picked.version) {
    return current
  }
  return picked
}

export async function catchUpMessages(
  fetchPage: (since: number, limit: number) => Promise<Message[]>,
  startSeq: number,
  options: { pageSize?: number; maxPages?: number; isCancelled?: () => boolean } = {},
): Promise<Message[]> {
  const pageSize = options.pageSize ?? 100
  const maxPages = options.maxPages ?? 50
  const isCancelled = options.isCancelled ?? (() => false)
  let cursor = Math.max(0, startSeq)
  const collected: Message[] = []
  for (let pageIndex = 0; pageIndex < maxPages; pageIndex++) {
    if (isCancelled()) return []
    const page = await fetchPage(cursor, pageSize)
    if (isCancelled()) return []
    if (!page.length) break
    collected.push(...page)
    const lastSeq = page[page.length - 1].seq
    if (lastSeq <= cursor || page.length < pageSize) break
    cursor = lastSeq
  }
  return collected
}

export function createUpdatePoller(options: {
  fetchStatus: () => Promise<UpdateStatus>
  onStatus: (status: UpdateStatus) => void
  onRestarting: () => void
  readonly activeState: UpdateState | undefined
  readonly canRestart: boolean
  intervalMs?: number
  setTimeoutFn?: (fn: () => void, ms: number) => number
  clearTimeoutFn?: (id: number) => void
}) {
  const setTimer = options.setTimeoutFn ?? ((fn, ms) => window.setTimeout(fn, ms))
  const clearTimer = options.clearTimeoutFn ?? (id => window.clearTimeout(id))
  let stopped = false
  let notified = false
  let timer: number | undefined

  function notifyRestarting() {
    if (stopped || notified) return
    notified = true
    options.onRestarting()
  }

  function schedule() {
    if (!stopped) timer = setTimer(poll, options.intervalMs ?? 1200)
  }

  async function poll() {
    timer = undefined
    if (stopped) return
    let status: UpdateStatus
    try {
      status = await options.fetchStatus()
    } catch (error) {
      // The server can shut down before a poll sees the restarting state.
      const code = (error as { status?: number } | null)?.status
      if ((!code || code === 408 || code >= 500) && options.activeState === 'updating' && options.canRestart) {
        notifyRestarting()
      }
      schedule()
      return
    }
    if (stopped) return
    options.onStatus(status)
    if (status.state === 'restarting') notifyRestarting()
    schedule()
  }

  schedule()
  return {
    stop() {
      stopped = true
      if (timer !== undefined) clearTimer(timer)
      timer = undefined
    },
  }
}

export interface ReconnectControllerOptions {
  connect: (
    onEvent: (event: ServerEvent) => void,
    onError: () => void,
    onOpen: () => void,
  ) => () => void
  onEvent: (event: ServerEvent) => void
  onReconnect: () => void
  onStateChange: (reconnecting: boolean) => void
  setTimeoutFn?: (fn: () => void, ms: number) => number
  clearTimeoutFn?: (id: number) => void
  maxBackoffMs?: number
}

export function createReconnectController(options: ReconnectControllerOptions) {
  const setTimer = options.setTimeoutFn ?? ((fn, ms) => window.setTimeout(fn, ms))
  const clearTimer = options.clearTimeoutFn ?? (id => window.clearTimeout(id))
  const maxBackoffMs = options.maxBackoffMs ?? 30000

  let failures = 0
  let needsCatchup = false
  let reconnecting = false
  let stopped = false
  let timer: number | undefined
  let closeCurrent: (() => void) | undefined

  function setReconnecting(next: boolean) {
    if (reconnecting !== next) {
      reconnecting = next
      options.onStateChange(next)
    }
  }

  function start() {
    if (stopped) return
    let active = true
    closeCurrent = options.connect(
      event => {
        if (!active || stopped) return
        // Never clear needsCatchup on incoming events; open-triggered resync runs independently.
        options.onEvent(event)
      },
      () => {
        if (!active || stopped) return
        active = false
        closeCurrent?.()
        closeCurrent = undefined
        needsCatchup = true
        setReconnecting(true)
        const delay = Math.min(maxBackoffMs, 1000 * 2 ** failures++)
        timer = setTimer(start, delay)
      },
      () => {
        if (!active || stopped) return
        failures = 0
        setReconnecting(false)
        if (needsCatchup) {
          needsCatchup = false
          options.onReconnect()
        }
      },
    )
  }

  start()
  return {
    stop() {
      stopped = true
      closeCurrent?.()
      closeCurrent = undefined
      if (timer !== undefined) {
        clearTimer(timer)
        timer = undefined
      }
    },
  }
}
