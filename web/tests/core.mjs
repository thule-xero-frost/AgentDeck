import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { api, ApiError, connectEvents } from '../src/api.ts'
import { buildInvitePrompt, isValidHandle } from '../src/invitePrompt.ts'
import { detectLanguage, t } from '../src/i18n.ts'
import {
  isSafeUrl, mermaidConfig, parseCSV, parseDiff, renderMarkdown, renderMarkdownDocument, renderMermaid,
} from '../src/markdown.ts'
import {
  creationOptions, fromBase64url, requestOptions, toBase64url, windowsHelloAvailable,
} from '../src/webauthn.ts'

test('Markdown escapes raw HTML, attributes and embedded code', () => {
  const html = renderMarkdown('<script>alert(1)</script>\n\n<img src=x onerror=alert(2)>')
  assert.doesNotMatch(html, /<(?:script|img)\b/i)
  assert.match(html, /&lt;script&gt;/)
  const doc = renderMarkdownDocument('~~~js"onclick="x\n</code><img onerror=x>\n~~~\n\n~~~ts\nlet n = 1\n~~~', 'zh')
  assert.doesNotMatch(doc.html, /<img|onclick=/)
  assert.match(doc.html, /&lt;\/code&gt;/)
  assert.match(doc.html, /data-copy-code="0">复制代码/)
  assert.match(doc.html, /data-copy-code="1"/)
  assert.deepEqual(doc.codeBlocks, ['</code><img onerror=x>\n', 'let n = 1\n'])
})

test('only explicit HTTP, HTTPS and mailto links pass', () => {
  for (const value of ['https://example.org/a?x=1&y=2', 'HTTP://localhost:42917', 'mailto:me@example.org']) {
    assert.equal(isSafeUrl(value), true)
    assert.match(renderMarkdown('[link](' + value + ')'), /<a href=.*noopener noreferrer/)
  }
  assert.match(renderMarkdown('![a](https://example.org/x.png)'), /<img src="https:\/\/example.org\/x.png"/)
  assert.doesNotMatch(renderMarkdown('![a](mailto:a@b.co)'), /<img/)
  assert.doesNotMatch(renderMarkdown('[empty]() ![empty]( )'), /(?:href|src)=/)
  for (const value of [
    'javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'javascript&#58;alert(1)', 'jav&#x61;script:alert(1)',
    'java\tscript:bad', 'java\nscript:bad', 'vbscript:msgbox(1)', 'data:image/png;base64,AAAA',
    'DATA:image/svg+xml,foo', 'data:text/html,hello', 'file:///C:/foo', 'ftp://example.org',
    '//example.org', '/api/files/raw', '#anchor', 'https:javascript:alert(1)', 'https://', 'https:\\evil',
  ]) {
    assert.equal(isSafeUrl(value), false, value)
    for (const input of ['[x](' + value + ')', '![x](' + value + ')', '<' + value + '>', '[x][ref]\n\n[ref]: ' + value]) {
      assert.doesNotMatch(renderMarkdown(input), /<(?:a|img)\b/i, input)
    }
  }
})

test('KaTeX respects math boundaries and disables trusted commands', () => {
  assert.match(renderMarkdown('$x^2$'), /class="katex"/)
  assert.match(renderMarkdown('$$\n\\frac{1}{2}\n$$'), /katex-display/)
  assert.doesNotMatch(renderMarkdown('Price $5 and $10, \\$x\\$, `$x$`'), /katex/)
  assert.doesNotMatch(renderMarkdown('$\\href{javascript:alert(1)}{click}$'), /<a\b|href="/)
  assert.doesNotMatch(renderMarkdown('$\\htmlClass{x}{<img>}$'), /<img/)
})

test('ordered outlines restart at one and nest independently', () => {
  const html = renderMarkdown('7. first\n7. second\n   1. nested\n   1. nested again')
  assert.doesNotMatch(html, /start=/)
  assert.equal(html.match(/<ol class="outline">/g).length, 2)
  assert.equal(html.match(/<li>/g).length, 4)
})

test('Mermaid source is inert until rendering and cannot reconfigure the renderer', async () => {
  const doc = renderMarkdownDocument('~~~mermaid\nflowchart LR\nA-->B\n~~~\n~~~mermaid\n<script>x</script>\n~~~')
  assert.deepEqual(doc.diagrams, ['flowchart LR\nA-->B\n', '<script>x</script>\n'])
  assert.match(doc.html, /data-mermaid="1"/)
  assert.doesNotMatch(doc.html, /<script>/)
  assert.equal(mermaidConfig.securityLevel, 'strict')
  assert.equal(mermaidConfig.htmlLabels, false)
  assert.equal(mermaidConfig.flowchart.htmlLabels, false)
  assert.equal(mermaidConfig.startOnLoad, false)
  await assert.rejects(renderMermaid('%%{init: {"securityLevel":"loose"}}%%\ngraph TD'), /disabled/)
  await assert.rejects(renderMermaid('---\nconfig:\n  htmlLabels: true\n---\ngraph TD'), /disabled/)
})

test('CSV preserves BOM-free text, embedded CRLF, quotes, empty cells and delimiters', () => {
  assert.deepEqual(parseCSV('\uFEFFname,notes,extra\r\n"a,b","line 1\r\n""line 2""",\r\n,,""\r\n'), [
    ['name', 'notes', 'extra'], ['a,b', 'line 1\r\n"line 2"', ''], ['', '', ''],
  ])
  assert.deepEqual(parseCSV('a\tb\n0\t=1+2', '\t'), [['a', 'b'], ['0', '=1+2']])
  assert.deepEqual(parseCSV(''), [])
  assert.deepEqual(parseCSV('""'), [['']])
  assert.deepEqual(parseCSV('<x>,__proto__,'), [['<x>', '__proto__', '']])
  for (const value of ['"unclosed', 'x"y', '"a"b']) assert.throws(() => parseCSV(value), SyntaxError)
})

test('unified diffs track old and new line numbers and distinguish headers from content', () => {
  const lines = parseDiff('diff --git a/x b/x\r\n--- a/x\r\n+++ b/x\r\n@@ -2,2 +4,2 @@ title\r\n foo\r\n--- old\r\n+++ new\r\n\\ No newline at end of file\r\n@@ -5,0 +8 @@\r\n+x\r\n')
  assert.deepEqual(lines.map(line => line.kind), ['meta', 'header', 'header', 'hunk', 'context', 'delete', 'add', 'meta', 'hunk', 'add'])
  assert.deepEqual(lines.slice(4, 7).map(line => [line.oldLine, line.newLine]), [[2, 4], [3, null], [null, 5]])
  assert.equal(lines.at(-1).newLine, 8)
  assert.deepEqual(parseDiff(''), [])
})

const invite = { room: 'team-1', platform: 'codex', handle: 'Dev_1', mode: 'powershell' }
test('invites use the real PowerShell and Bash CLI syntax and local server port', () => {
  const ps = buildInvitePrompt(invite)
  assert.match(ps, /\$env:AGENTDECK_URL = 'http:\/\/localhost:42917'/)
  assert.match(ps, /\$env:AGENTDECK_ROOM = 'team-1'/)
  assert.match(ps, /agentdeck join Dev_1 --platform codex --platform-session-ref \$env:AGENTDECK_ID/)
  assert.match(ps, /Codex thread ID/)
  assert.match(ps, /agentdeck unread/)
  const bash = buildInvitePrompt({ ...invite, platform: 'claude', mode: 'bash', convId: 'session-1' })
  assert.match(bash, /export AGENTDECK_ID='session-1'/)
  assert.match(bash, /--platform claude --platform-session-ref "\$AGENTDECK_ID"/)
  assert.doesNotMatch(bash, /\$env:/)
})

test('native MCP invites use tools and resources without shell commands', () => {
  for (const platform of ['antigravity', 'codex', 'claude', 'other']) {
    const prompt = buildInvitePrompt({ ...invite, platform, mode: 'mcp', convId: 'session-1' })
    const join = prompt.split('\n').find(line => line.startsWith('join '))
    assert.deepEqual(JSON.parse(join.slice(5)), {
      room: 'team-1', conv_id: 'session-1', handle: 'Dev_1', platform, platform_session_ref: 'session-1',
    })
    assert.match(prompt, /agentdeck:\/\/rooms\/team-1\/rule/)
    assert.match(prompt, /board_list /)
    assert.doesNotMatch(prompt, /agentdeck join|\$env:|export /)
  }
})

test('invites reject reserved handles, shell interpolation and malformed IDs', () => {
  for (const handle of ['@bot', '0bad', 'bad;ls', 'abc\n', 'x'.repeat(65), 'all', 'Human', 'VERIFIED_HUMAN', 'everyone', 'here', 'system']) {
    assert.equal(isValidHandle(handle), false)
    assert.throws(() => buildInvitePrompt({ ...invite, handle }))
  }
  assert.equal(isValidHandle('a' + '-'.repeat(63)), true)
  assert.equal(isValidHandle('alice', 'ALICE'), false)
  assert.throws(() => buildInvitePrompt({ ...invite, room: "x'; ls" }))
  assert.throws(() => buildInvitePrompt({ ...invite, convId: '$(echo x)' }))
})

test('Windows Hello converts binary options without changing the server challenge', async () => {
  const bytes = Uint8Array.of(251, 255, 0, 1)
  assert.equal(toBase64url(bytes), '-_8AAQ')
  assert.deepEqual(fromBase64url('-_8AAQ'), bytes)
  assert.throws(() => fromBase64url('x'))
  assert.throws(() => fromBase64url('a+b/'))
  const descriptors = [{ type: 'public-key', id: '-_8AAQ' }]
  const input = { challenge: '-_8AAQ', user: { id: 'AQ' }, excludeCredentials: descriptors }
  const registration = creationOptions(input)
  assert.deepEqual(registration.challenge, bytes)
  assert.deepEqual(registration.user.id, Uint8Array.of(1))
  assert.deepEqual(registration.excludeCredentials[0].id, bytes)
  assert.deepEqual(requestOptions({ challenge: 'AQ', allowCredentials: descriptors }).allowCredentials[0].id, bytes)
  assert.equal(input.challenge, '-_8AAQ')
  assert.equal(await windowsHelloAvailable(), false)
})

function replaceGlobal(ctx, name, descriptor) {
  const old = Object.getOwnPropertyDescriptor(globalThis, name)
  Object.defineProperty(globalThis, name, { configurable: true, ...descriptor })
  ctx.after(() => {
    if (old) Object.defineProperty(globalThis, name, old)
    else delete globalThis[name]
  })
}

test('unlock token stays with caller, only explicit status and human sends use the header', async ctx => {
  for (const name of ['localStorage', 'sessionStorage', 'document']) {
    replaceGlobal(ctx, name, { get() { assert.fail('Unexpected access to ' + name) } })
  }
  const calls = []
  const secret = 'test-in-memory-grant'
  ctx.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push({ path, ...options })
    return Response.json(path === '/api/auth/unlock' ? { token: secret } : {})
  })
  const { token } = await api.unlock({ password: 'test-proof' })
  await api.authStatus()
  await api.authStatus(token)
  await api.sendHuman('general', { content: 'hi' }, token)
  await api.sendHuman('general', { content: 'strict' }, { password: 'once' })
  await api.lock()
  await api.authStatus()
  assert.deepEqual(calls.map(call => call.headers.get('X-Human-Unlock-Token')), [null, null, secret, secret, null, null, null])
  for (const call of calls) {
    assert.equal(call.credentials, 'omit')
    assert.equal(call.cache, 'no-store')
    assert.equal(call.redirect, 'error')
    assert.equal(call.headers.has('Cookie'), false)
    assert.equal((call.path + (call.body ?? '')).includes(secret), false)
  }
  assert.deepEqual(JSON.parse(calls[3].body), { content: 'hi' })
  assert.deepEqual(JSON.parse(calls[4].body), { content: 'strict', password: 'once' })
  for (const file of ['api.ts', 'webauthn.ts', 'App.tsx', 'main.tsx']) {
    const src = await readFile(new URL('../src/' + file, import.meta.url), 'utf8')
    assert.doesNotMatch(src, /localStorage|sessionStorage|document\.cookie/)
  }
})

test('API preserves false and zero, encodes parameters, and uploads multipart files', async ctx => {
  const calls = []
  ctx.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push({ path, ...options })
    return Response.json({})
  })
  await api.messages('测试', { since: 0, limit: 10, pinned_only: false })
  await api.messageRange('x', 2, 8)
  await api.globalSearch('a & b', { offset: 0 })
  await api.pin('x', 42, false)
  await api.putBoard('x', 'key ?#', { value: 'v' })
  await api.advanceWorkflow('x', 7, { version: 1, notify: false })
  await api.watch('a+b', 0)
  await api.upload('x', new File(['abc'], 'a.txt'))
  assert.deepEqual(calls.map(c => c.method + ' ' + c.path), [
    'GET /api/rooms/%E6%B5%8B%E8%AF%95/messages?since=0&limit=10&pinned_only=false',
    'GET /api/rooms/x/messages/range?from_seq=2&to_seq=8',
    'GET /api/search?q=a+%26+b&offset=0',
    'DELETE /api/rooms/x/messages/42/pin',
    'PUT /api/rooms/x/board/key%20%3F%23',
    'POST /api/rooms/x/workflows/7/advance',
    'GET /api/agents/a%2Bb/watch?timeout=0',
    'POST /api/rooms/x/upload',
  ])
  assert.equal(calls.at(-1).body.get('file').name, 'a.txt')
  assert.equal(calls.at(-1).headers.has('Content-Type'), false)
  assert.equal(api.rawUrl('C:\\a & b.txt'), '/api/files/raw?path=C%3A%5Ca+%26+b.txt')
  assert.equal(api.exportUrl('x', 'json'), '/api/rooms/x/export?format=json')
})

test('validation errors omit submitted secrets', async ctx => {
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({
    detail: [{ msg: 'Invalid password', input: 'private-value' }],
  }, { status: 422 }))
  await assert.rejects(api.setupPassword('private-value'), error =>
    error instanceof ApiError && error.status === 422 && error.message === 'Invalid password')
})

test('SSE scopes to the chosen room, handles invalid data and closes', ctx => {
  let stream, received, errors = 0
  replaceGlobal(ctx, 'EventSource', { value: class {
    constructor(url) { this.url = url; stream = this }
    close() { this.closed = true }
  } })
  const close = connectEvents(event => { received = event }, 'a & b', () => { errors++ })
  assert.equal(stream.url, '/api/events?room=a+%26+b')
  stream.onmessage({ data: 'invalid' })
  stream.onmessage({ data: '{"type":"human_alert","seq":3}' })
  assert.equal(errors, 1)
  assert.deepEqual(received, { type: 'human_alert', seq: 3 })
  close()
  assert.equal(stream.closed, true)
})

test('English and Chinese labels use locale fallback', () => {
  assert.equal(t(detectLanguage('zh-CN'), 'openWith'), '打开方式')
  assert.equal(t(detectLanguage('de-DE'), 'reveal'), 'Show in Explorer')
})
