import MarkdownIt from 'markdown-it'
import katex from 'katex'
import type { MermaidConfig } from 'mermaid'
import { t, type Language } from './i18n.ts'

export function isSafeUrl(value: string): boolean {
  if (/[\s\\\u0000-\u001f\u007f]/u.test(value) || !/^(?:https?:\/\/[^/?#]|mailto:[^/?#])/i.test(value)) {
    return false
  }
  try {
    const url = new URL(value)
    return url.protocol === 'http:' || url.protocol === 'https:' || url.protocol === 'mailto:'
  } catch {
    return false
  }
}

const md = new MarkdownIt({ html: false, linkify: false })
md.validateLink = isSafeUrl
md.renderer.rules.link_open = (tokens, index, options, _env, renderer) => {
  // Markdown-it accepts an empty destination without calling validateLink.
  if (!isSafeUrl(tokens[index].attrGet('href') ?? '')) return '<a>'
  tokens[index].attrSet('rel', 'noopener noreferrer nofollow')
  return renderer.renderToken(tokens, index, options)
}
const renderImage = md.renderer.rules.image!
md.renderer.rules.image = (tokens, index, options, env, renderer) => {
  const token = tokens[index]
  const src = token.attrGet('src') ?? ''
  if (!isSafeUrl(src) || !/^https?:\/\//i.test(src)) return md.utils.escapeHtml(token.content)
  token.attrSet('referrerpolicy', 'no-referrer')
  token.attrSet('loading', 'lazy')
  return renderImage(tokens, index, options, env, renderer)
}

// Use Markdown tokens so neither escaped dollars nor code spans become math.
md.inline.ruler.before('escape', 'math', (state, silent) => {
  const { src, pos, posMax } = state
  if (src[pos] !== '$') return false
  const delimiter = src[pos + 1] === '$' ? '$$' : '$'
  const start = pos + delimiter.length
  if (delimiter === '$' && /\s/.test(src[start])) return false
  for (let end = start; end < posMax; end++) {
    if (src[end] === '\\') {
      end++
      continue
    }
    if (src[end] === '`' || (delimiter === '$' && src[end] === '\n')) return false
    if (!src.startsWith(delimiter, end) || end + delimiter.length > posMax) continue
    if (end === start || (delimiter === '$' && (/\s/.test(src[end - 1]) || /\d/.test(src[end + 1])))) return false
    if (!silent) {
      const token = state.push('math', 'span', 0)
      token.markup = delimiter
      token.content = src.slice(start, end)
    }
    state.pos = end + delimiter.length
    return true
  }
  return false
})

function math(source: string, displayMode: boolean): string {
  try {
    return katex.renderToString(source, {
      displayMode, trust: false, strict: 'error', throwOnError: true, maxExpand: 500, maxSize: 20,
    })
  } catch {
    return '<code class="math-error">' + md.utils.escapeHtml(source) + '</code>'
  }
}
md.renderer.rules.math = (tokens, index) => math(tokens[index].content, tokens[index].markup === '$$')

// Let each ordered list number its children, including repeated or skipped source markers.
md.renderer.rules.ordered_list_open = () => '<ol class="outline">\n'

export interface MarkdownDocument {
  html: string
  diagrams: string[]
  codeBlocks: string[]
}
type RenderContext = Omit<MarkdownDocument, 'html'> & { language: Language }
md.renderer.rules.fence = (tokens, index, _options, env: RenderContext) => {
  const { info, content } = tokens[index]
  const label = info.trim().split(/\s+/, 1)[0].toLowerCase()
  if (label === 'math' || label === 'katex') return math(content, true)
  const code = md.utils.escapeHtml(content)
  if (label === 'mermaid') {
    const id = env.diagrams.push(content) - 1
    return '<figure class="diagram" data-mermaid="' + id + '"><pre>' + code + '</pre></figure>\n'
  }
  const id = env.codeBlocks.push(content) - 1
  const lang = /^[a-z0-9_+#.-]{1,40}$/.test(label) ? label : 'text'
  return '<div class="code-block"><div class="code-toolbar"><span>' + lang +
    '</span><button type="button" data-copy-code="' + id + '">' + t(env.language, 'copy') +
    '</button></div><pre><code class="language-' + lang + '">' + code + '</code></pre></div>\n'
}

export function renderMarkdownDocument(source: string, language: Language = 'en'): MarkdownDocument {
  const context: RenderContext = { language, diagrams: [], codeBlocks: [] }
  const html = md.render(source, context)
  return { html, diagrams: context.diagrams, codeBlocks: context.codeBlocks }
}

export function renderMarkdown(source: string, language?: Language): string {
  return renderMarkdownDocument(source, language).html
}

export async function copyCodeBlock(doc: MarkdownDocument, index: number): Promise<void> {
  if (!Number.isInteger(index) || index < 0 || index >= doc.codeBlocks.length) throw new RangeError('Unknown code block')
  await navigator.clipboard.writeText(doc.codeBlocks[index])
}

export const mermaidConfig = {
  startOnLoad: false,
  securityLevel: 'strict',
  htmlLabels: false,
  flowchart: { htmlLabels: false },
  suppressErrorRendering: true,
  maxTextSize: 50_000,
} satisfies MermaidConfig

let diagramId = 0
export async function renderMermaid(source: string): Promise<string> {
  // Diagram-level configuration must never override site settings.
  if (/%%\s*\{|^\s*---/m.test(source)) throw new Error('Mermaid configuration directives are disabled')
  const { default: mermaid } = await import('mermaid')
  const isLight = typeof document !== 'undefined' && document.documentElement.dataset.theme === 'light'
  mermaid.initialize({ ...mermaidConfig, theme: isLight ? 'default' : 'dark' })
  const { svg } = await mermaid.render('ct-diagram-' + ++diagramId, source)
  return svg
}

export type DiffKind = 'meta' | 'header' | 'hunk' | 'add' | 'delete' | 'context'
export interface DiffLine {
  kind: DiffKind
  text: string
  oldLine: number | null
  newLine: number | null
}

export function parseDiff(source: string): DiffLine[] {
  const lines = source.split(/\r\n?|\n/)
  if (lines.at(-1) === '') lines.pop()
  let old = 0, next = 0, removed = 0, added = 0
  return lines.map(text => {
    const line: DiffLine = { kind: 'meta', text, oldLine: null, newLine: null }
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text)
    if (hunk) {
      line.kind = 'hunk'
      old = Number(hunk[1])
      removed = Number(hunk[2] ?? 1)
      next = Number(hunk[3])
      added = Number(hunk[4] ?? 1)
    } else if (text.startsWith('diff ')) {
      removed = added = 0
    } else if (!removed && !added && /^(?:---|\+\+\+)\s/.test(text)) {
      line.kind = 'header'
    } else if (/^[ +\-]/.test(text)) {
      line.kind = text[0] === '+' ? 'add' : text[0] === '-' ? 'delete' : 'context'
      if (removed > 0 && line.kind !== 'add') {
        line.oldLine = old++
        removed--
      }
      if (added > 0 && line.kind !== 'delete') {
        line.newLine = next++
        added--
      }
    }
    return line
  })
}

// Preserve cell text verbatim (including formulas). Render cells as text nodes.
export function parseCSV(input: string, delimiter: ',' | '\t' = ','): string[][] {
  const source = input.replace(/^\uFEFF/, '')
  const rows: string[][] = []
  let row: string[] = []
  let field = ''
  let quoted = false
  let closed = false
  for (let i = 0; i < source.length; i++) {
    const char = source[i]
    if (quoted) {
      if (char !== '"') field += char
      else if (source[i + 1] === '"') {
        field += '"'
        i++
      } else {
        quoted = false
        closed = true
      }
    } else if (char === delimiter || char === '\r' || char === '\n') {
      row.push(field)
      field = ''
      closed = false
      if (char !== delimiter) {
        rows.push(row)
        row = []
        if (char === '\r' && source[i + 1] === '\n') i++
      }
    } else if (closed) {
      throw new SyntaxError('Unexpected text after closing quote')
    } else if (char === '"') {
      if (field) throw new SyntaxError('Unexpected quote in unquoted field')
      quoted = true
    } else field += char
  }
  if (quoted) throw new SyntaxError('Unclosed CSV field')
  if (row.length || field || closed) rows.push([...row, field])
  return rows
}
