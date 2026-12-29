import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import {
  activeQuotaProviders, filterMentions, filterQuotaGroups, insertMention, mentionAt, parseSlash, transitionUnlock,
} from '../src/composerHelpers.ts'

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
