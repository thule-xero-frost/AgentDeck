import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import {
  activeQuotaProviders, filterMentions, filterQuotaGroups, insertMention, mentionAt, parseSlash, transitionUnlock,
} from '../src/composerHelpers.ts'
import {
  applyAckUpdates, catchUpMessages, createReconnectController, createUpdatePoller, formatWorkflowHash,
  mergeMessages, parseWorkflowHash, rebaseTaskDraft, resolveRoomFilePath, selectWorkflow,
} from '../src/liveHelpers.ts'

const source = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8')

test('mentions follow the caret and exclude addresses, paths and invalid handles', () => {
  assert.deepEqual(mentionAt('Hi @Al,', 6), { start: 3, end: 6, query: 'Al' })
  assert.deepEqual(mentionAt('(@', 2), { start: 1, end: 2, query: '' })
  for (const text of ['foo@bar', '/@bar', 'user+@bar', '@9', '@@bar', 'Hi @Bob ', '@' + 'b'.repeat(65)])
    assert.equal(mentionAt(text, text.length), null, text)
  assert.equal(mentionAt('@Bob.com', 4), null)
  assert.equal(mentionAt('你好 @', 5), null)
  assert.deepEqual(filterMentions(['Bob', 'alice', 'ALICE', 'All', 'Ali-2', 'a b', 'Alice_1'], 'AL'),
    ['alice', 'All', 'Ali-2', 'Alice_1'])
})

test('mention insertion replaces only the active word and preserves punctuation and spacing', () => {
  assert.deepEqual(insertMention('Hi @albert, @Bo', 6, 'Alice'), { text: 'Hi @Alice, @Bo', caret: 9 })
  assert.deepEqual(insertMention('@a rest', 2, 'Al'), { text: '@Al rest', caret: 4 })
  assert.deepEqual(insertMention('Hi @', 4, 'Dev'), { text: 'Hi @Dev ', caret: 8 })
  assert.deepEqual(insertMention('x@y', 3, 'Dev'), { text: 'x@y', caret: 3 })
  assert.deepEqual(insertMention('@', 1, 'a b'), { text: '@', caret: 1 })
})

test('slash commands parse whole commands only, retaining argument case', () => {
  for (const command of ['board', 'task', 'alarm', 'workflow', 'pin', 'export', 'clear'])
    assert.deepEqual(parseSlash('/' + command), { command, args: '' })
  assert.deepEqual(parseSlash(' /TASK   Review PR #4 '), { command: 'task', args: 'Review PR #4' })
  assert.deepEqual(parseSlash('/pin #82'), { command: 'pin', args: '#82' })
  for (const text of ['/', '/clearance', 'a /task', '/other', '/pin/4', '/clear\nmessage'])
    assert.equal(parseSlash(text), null)
})

test('timed unlock expires at its absolute deadline even after a suspended tab', () => {
  const action = { type: 'unlock', token: 'volatile', minutes: 5 }
  const grant = transitionUnlock(null, action, 'session_unlock', 100)
  assert.deepEqual(grant, { token: 'volatile', expiresAt: 300100 })
  const tick = { type: 'tick' }
  assert.equal(transitionUnlock(grant, tick, 'session_unlock', 300099), grant)
  assert.equal(transitionUnlock(grant, tick, 'session_unlock', 300100), null)
  assert.equal(transitionUnlock(grant, tick, 'session_unlock', 900000), null)
  for (const minutes of [NaN, -1, Infinity, 0])
    assert.equal(transitionUnlock(null, { ...action, minutes }, 'session_unlock', 100), null)
})

test('lock, password change and strict mode discard the grant immediately', () => {
  const action = { type: 'unlock', token: 'temporary', minutes: 30 }
  const grant = transitionUnlock(null, action, 'session_unlock', 0)
  for (const type of ['lock', 'passwordChanged']) {
    const cleared = transitionUnlock(grant, { type }, 'session_unlock', 1)
    assert.equal(cleared, null)
    assert.equal(transitionUnlock(cleared, { type: 'tick' }, 'session_unlock', 2), null)
  }
  assert.equal(transitionUnlock(grant, { type: 'tick' }, 'strict', 1), null)
  assert.equal(transitionUnlock(null, action, 'strict', 1), null)
})

test('auth code keeps the grant in a React ref and avoids persistent browser storage', async () => {
  const files = ['App.tsx', 'components/AuthModal.tsx', 'components/UpdatePanel.tsx', 'composerHelpers.ts', 'api.ts', 'webauthn.ts']
  const sources = await Promise.all(files.map(source))
  for (const text of sources) assert.doesNotMatch(text, /\b(cookie|cookieStore|localStorage|sessionStorage|indexedDB)\b/i)
  assert.match(sources[1], /useRef<Unlock>\(null\)/)
  assert.match(sources[2], /https:\\\/\\\/github\\\.com\\\//)
  assert.match(sources[4], /credentials: 'omit'/)
  assert.match(sources[4], /headers\.set\('X-Human-Unlock-Token', token\)/)
})

test('every PreviewDrawer iframe is restricted to sandboxed scripts and an opaque origin', async () => {
  const drawer = await source('components/PreviewDrawer.tsx')
  const frames = drawer.match(/<iframe\b[^>]*>/g)
  assert.ok(frames?.length)
  for (const frame of frames) assert.match(frame, /\bsandbox=["']allow-scripts["']/)
  assert.doesNotMatch(drawer, /allow-same-origin/i)
})

test('MessageMarkdown SVG sanitizer blocks control-char hrefs, animation tags, and templates', async () => {
  const md = await source('components/MessageMarkdown.tsx')
  for (const tag of ['script', 'foreignobject', 'set', 'animate', 'animatetransform', 'animatemotion', 'handler', 'template', 'base']) {
    assert.ok(md.includes(`'${tag}'`), `Missing unsafe SVG tag: ${tag}`)
  }
  assert.match(md, /replace\(\/\[\\u0000-\\u0020\]\+\/g/)
  assert.match(md, /startsWith\('#'\)/)
  assert.match(md, /\^https\?:\\\/\\\//i)
})

test('quota panel filters strictly to joined room platforms and matching Antigravity model groups', () => {
  assert.deepEqual(activeQuotaProviders([]), [])
  assert.deepEqual(activeQuotaProviders([{ platform: 'antigravity', provider: null }]), ['antigravity'])
  assert.deepEqual(
    activeQuotaProviders([
      { platform: 'codex', provider: null },
      { platform: 'antigravity', provider: null },
      { platform: 'other', provider: null },
    ]),
    ['antigravity', 'codex'],
  )
  const groups = [{ name: 'Gemini Models' }, { name: 'Claude and GPT models' }]
  assert.deepEqual(
    filterQuotaGroups(groups, [{ platform: 'antigravity', provider: null, model: 'Gemini 4 Neon', handle: 'Gemini' }], false),
    [{ name: 'Gemini Models' }],
  )
  assert.deepEqual(
    filterQuotaGroups(groups, [{ platform: 'antigravity', provider: null, model: 'Claude Opus 5.5', handle: 'Opus' }], false),
    [{ name: 'Claude and GPT models' }],
  )
  assert.deepEqual(
    filterQuotaGroups(groups, [{ platform: 'antigravity', provider: null, model: 'Gemini 4 Neon', handle: 'Gemini' }], true),
    groups,
  )
})

function updatePollHarness(fetchStatus, active = { state: 'updating', can_restart: true }) {
  const events = []
  let pending
  const poller = createUpdatePoller({
    fetchStatus,
    get activeState() { return active.state },
    get canRestart() { return active.can_restart },
    onStatus: status => events.push(status),
    onRestarting: () => events.push('restart'),
    setTimeoutFn(fn, ms) {
      assert.equal(ms, 1200)
      assert.equal(pending, undefined)
      pending = fn
      return 0
    },
    clearTimeoutFn(id) {
      assert.equal(id, 0)
      pending = undefined
    },
  })
  return {
    events,
    stop: poller.stop,
    get scheduled() { return Boolean(pending) },
    tick() {
      assert.ok(pending)
      const run = pending
      pending = undefined
      return run()
    },
  }
}

test('update polls wait for each response, forward status and signal restarting once', async () => {
  const first = Promise.withResolvers()
  const restarting = { state: 'restarting', progress: 100 }
  let calls = 0
  const poll = updatePollHarness(() => ++calls === 1 ? first.promise : Promise.resolve(restarting))
  const inFlight = poll.tick()
  assert.equal(calls, 1)
  assert.equal(poll.scheduled, false)
  const updating = { state: 'updating', progress: 65 }
  first.resolve(updating)
  await inFlight
  await poll.tick()
  await poll.tick()
  assert.deepEqual(poll.events, [updating, restarting, 'restart', restarting])
  assert.equal(poll.scheduled, true)
  poll.stop()
  assert.equal(poll.scheduled, false)
})

test('update polls silently retry 503 and network failures without assuming a manual restart', async () => {
  const active = { state: 'updating', can_restart: false }
  const failures = [Object.assign(new Error('Unavailable'), { status: 503 }), new TypeError('Failed to fetch')]
  const ready = { state: 'restart_required' }
  const poll = updatePollHarness(async () => {
    if (failures.length) throw failures.shift()
    return ready
  }, active)
  await poll.tick()
  active.state = 'restart_required'
  active.can_restart = true
  await poll.tick()
  assert.deepEqual(poll.events, [])
  await poll.tick()
  assert.deepEqual(poll.events, [ready])
  poll.stop()
})

test('disconnect during an automatic update starts restart waiting once even if the restart event is missed', async () => {
  const active = { state: 'updating', can_restart: false }
  const poll = updatePollHarness(async () => { throw new TypeError('Failed to fetch') }, active)
  await poll.tick()
  assert.deepEqual(poll.events, [])
  active.can_restart = true
  await poll.tick()
  await poll.tick()
  assert.deepEqual(poll.events, ['restart'])
  poll.stop()
})

test('stopping update polls ignores late responses and disconnects without rescheduling', async () => {
  for (const failed of [false, true]) {
    const request = Promise.withResolvers()
    const poll = updatePollHarness(() => request.promise)
    const inFlight = poll.tick()
    poll.stop()
    if (failed) request.reject(new TypeError('Failed to fetch'))
    else request.resolve({ state: 'restarting' })
    await inFlight
    assert.deepEqual(poll.events, [])
    assert.equal(poll.scheduled, false)
  }
})

test('reconnect controller runs independent catch-up even if live events arrive immediately on open', async () => {
  let activeStream
  let timers = []
  let reconnects = 0
  const states = []
  const received = []
  const controller = createReconnectController({
    connect: (onEvent, onError, onOpen) => {
      const s = { onEvent, onError, onOpen, closed: false }
      activeStream = s
      return () => { s.closed = true }
    },
    onEvent: e => received.push(e),
    onReconnect: () => { reconnects++ },
    onStateChange: s => states.push(s),
    setTimeoutFn: (fn, ms) => { timers.push({ fn, ms }); return timers.length },
    clearTimeoutFn: () => {},
  })

  // Initial open should NOT trigger reconnect catch-up.
  activeStream.onOpen()
  assert.equal(reconnects, 0)

  // Disconnect -> stays reconnecting while hung (no 2s timer clearing it).
  activeStream.onError()
  assert.deepEqual(states, [true])
  assert.equal(timers.length, 1)
  timers.shift().fn()
  // Connection is open attempt still hanging: must remain reconnecting=true.
  assert.deepEqual(states, [true])

  // Reconnect succeeds and a live event arrives in the same tick right after open.
  activeStream.onOpen()
  activeStream.onEvent({ type: 'human_alert', seq: 999 })
  assert.equal(reconnects, 1)
  assert.deepEqual(states, [true, false])
  assert.equal(received.length, 1)

  // Now verify 250-message gap catch-up with interleaved room seqs + immediate live seq 552.
  const makeMsg = seq => ({
    seq, room_id: 1, sender_role: 'agent', sender_id: 'a', sender_handle: 'Alice',
    content: 'msg #' + seq, created_at: '2026-12-29T00:00:00Z', edited_at: null, deleted_at: null,
    reply_to_seq: null, kind: 'text', mentions: [], mentions_meta: [], media_items: [], file_refs: [],
    pinned: false, pinned_by: null, pinned_at: null, acks: [],
  })
  const beforeDisconnect = Array.from({ length: 50 }, (_, i) => makeMsg(i + 1))
  // 250 messages in this room with step=2 (interleaved with another room) -> seq 52..550
  const missed = Array.from({ length: 250 }, (_, i) => makeMsg(52 + i * 2))
  const liveMsg = makeMsg(552)
  const startSeq = beforeDisconnect.at(-1).seq
  // Simulate liveMsg arriving before catch-up resolves.
  let current = mergeMessages(beforeDisconnect, [liveMsg])
  const fetched = await catchUpMessages(
    async (since, limit) => missed.filter(m => m.seq > since).slice(0, limit),
    startSeq,
    { pageSize: 100 },
  )
  current = mergeMessages(current, fetched)
  assert.equal(current.length, 301)
  assert.equal(current[0].seq, 1)
  assert.equal(current.at(-1).seq, 552)
  assert.equal(new Set(current.map(m => m.seq)).size, 301)
  for (let i = 1; i < current.length; i++) assert.ok(current[i].seq > current[i - 1].seq)

  // Cancellation on room switch drops stale pages.
  let cancelled = false
  const dropped = await catchUpMessages(async () => {
    cancelled = true
    return [makeMsg(999)]
  }, 1, { isCancelled: () => cancelled })
  assert.deepEqual(dropped, [])
  controller.stop()
})

test('selectWorkflow chooses by workflow ID before comparing version and applyAckUpdates patches receipts', () => {
  const oldDone = { id: 1, version: 11, status: 'completed', phase: 'completed' }
  const freshActive = { id: 2, version: 1, status: 'active', phase: 'independent_analysis' }
  // New workflow #2 v1 must NOT be blocked by older workflow #1 v11.
  assert.equal(selectWorkflow([freshActive, oldDone], null, oldDone)?.id, 2)
  assert.equal(selectWorkflow([freshActive, oldDone], 1, freshActive)?.id, 1)
  // Within the same ID, stale v1 must not overwrite newer v2.
  const newerSame = { ...freshActive, version: 2 }
  assert.equal(selectWorkflow([freshActive], 2, newerSame)?.version, 2)

  const msgs = [{ seq: 10, acks: [{ seq: 10, conv_id: 'b', status: 'pending' }] }]
  const updated = applyAckUpdates(msgs, [{ seq: 10, acks: [{ seq: 10, conv_id: 'b', status: 'acked' }] }])
  assert.equal(updated[0].acks[0].status, 'acked')
})

test('invite prompt supports dynamic server port while keeping default port 42917', async () => {
  const { buildInvitePrompt } = await import('../src/invitePrompt.ts')
  const custom = buildInvitePrompt({
    room: 'demo', platform: 'codex', handle: 'Dev', mode: 'powershell', serverUrl: 'http://localhost:51234',
  })
  assert.match(custom, /\$env:AGENTDECK_URL = 'http:\/\/localhost:51234'/)
  assert.throws(() => buildInvitePrompt({
    room: 'demo', platform: 'codex', handle: 'Dev', mode: 'powershell', serverUrl: "http://localhost:42917'; calc",
  }))
})

test('422 error formatting preserves field loc while never echoing submitted secrets', async ctx => {
  const { api, ApiError } = await import('../src/api.ts')
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({
    detail: [{ loc: ['body', 'content'], msg: 'String should have at most 4000 characters', input: 'SECRET_INPUT_VALUE' }],
  }, { status: 422 }))
  await assert.rejects(api.sendAgent('general', { conv_id: 'a', handle: 'Alice', content: 'x' }), err =>
    err instanceof ApiError
    && err.status === 422
    && err.message === 'content: String should have at most 4000 characters'
    && !err.message.includes('SECRET_INPUT_VALUE'))
})

test('rebaseTaskDraft preserves user edits without reverting others completed status or owner', () => {
  const initial = {
    title: 'Audit', description: '', status: 'todo', priority: 'high',
    assigneeSel: '', seq: '', filePath: '', due: '', order: '0',
  }
  const userDraft = { ...initial, description: 'Added review notes' }
  const latestServer = { ...initial, status: 'done', assigneeSel: 'member:b' }
  const merged = rebaseTaskDraft(userDraft, initial, latestServer)
  assert.equal(merged.description, 'Added review notes')
  assert.equal(merged.status, 'done')
  assert.equal(merged.assigneeSel, 'member:b')
})

test('workflow hash includes room slug and resolveRoomFilePath expands relative room files', () => {
  const hash = formatWorkflowHash('release-ops', 7)
  assert.equal(hash, '#room/release-ops/workflow/7')
  assert.deepEqual(parseWorkflowHash(hash), { slug: 'release-ops', wfId: 7 })
  assert.deepEqual(parseWorkflowHash('#workflow-3'), { wfId: 3 })
  assert.equal(
    resolveRoomFilePath({ slug: 'general', collab_dir: 'D:\\rooms\\general' }, 'final_report.md'),
    'D:\\rooms\\general\\final_report.md',
  )
  assert.equal(
    resolveRoomFilePath({ slug: 'general', collab_dir: 'D:\\rooms\\general' }, 'D:\\other\\a.md'),
    'D:\\other\\a.md',
  )
})
