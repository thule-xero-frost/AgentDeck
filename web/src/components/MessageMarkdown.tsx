import { memo, useEffect, useMemo, useRef } from 'react'
import { t, type Language } from '../i18n.ts'
import { copyCodeBlock, renderMarkdownDocument, renderMermaid } from '../markdown.ts'

// Decorate text nodes only. Never reinterpret code, mentions or diagram output as HTML.
function decorate(node: Text, pattern: RegExp, color: (token: string) => string, mention = false) {
  const text = node.data
  const fragment = document.createDocumentFragment()
  let offset = 0
  for (const match of text.matchAll(pattern)) {
    const token = match[0]
    const span = document.createElement('span')
    span.style.color = 'var(--' + color(token) + ')'
    if (mention) {
      span.className = 'mention'
      span.style.fontWeight = '600'
    }
    span.textContent = token
    fragment.append(text.slice(offset, match.index), span)
    offset = match.index + token.length
  }
  if (offset) {
    fragment.append(text.slice(offset))
    node.replaceWith(fragment)
  }
}

const mentions = /(?<![\p{L}\p{N}_@./\\+-])@[a-zA-Z][a-zA-Z0-9_-]{0,63}(?![\p{L}\p{N}_@/-]|\.[\p{L}\p{N}_])/gu
const tokens = /\/\/[^\n]*|#[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\b(?:const|let|var|function|class|type|interface|export|import|from|return|async|await|if|else|for|while|in|def|new|try|except|throw|catch|public|private|static|void|true|false|null|None|fn|use|select|where|insert|update|delete|\d+(?:\.\d+)?)\b/gi

function highlight(root: HTMLElement) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  const nodes: Text[] = []
  while (walker.nextNode()) nodes.push(walker.currentNode as Text)
  for (const node of nodes) {
    const parent = node.parentElement
    if (!parent || parent.closest('.katex,.diagram,.code-toolbar,.mention,a')) continue
    if (parent.matches('pre > code')) {
      decorate(node, tokens, value => /^[#/]/.test(value) ? 'muted'
        : /^["']/.test(value) ? 'success' : /^\d/.test(value) ? 'warning' : 'accent')
    } else if (!parent.closest('pre,code')) {
      decorate(node, mentions, () => 'accent', true)
    }
  }
}

const unsafeSvgTags = new Set([
  'script', 'foreignobject', 'iframe', 'object', 'embed', 'link', 'meta',
  'audio', 'video', 'set', 'animate', 'animatetransform', 'animatemotion',
  'handler', 'template', 'base',
])

function isSafeSvgHref(raw: string): boolean {
  const compact = raw.replace(/[\u0000-\u0020]+/g, '')
  if (!compact) return false
  if (compact.startsWith('#')) return true
  return /^https?:\/\//i.test(compact)
}

function mountSanitizedSvg(svgMarkup: string, label: string): SVGElement | null {
  const doc = new DOMParser().parseFromString(svgMarkup, 'text/html')
  const svg = doc.querySelector('svg')
  if (!svg) return null
  const walk = (el: Element) => {
    for (const child of Array.from(el.children)) {
      if (unsafeSvgTags.has(child.tagName.toLowerCase())) {
        child.remove()
      } else {
        walk(child)
      }
    }
    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase()
      if (name.startsWith('on')) {
        el.removeAttribute(attr.name)
      } else if ((name === 'href' || name === 'xlink:href') && !isSafeSvgHref(attr.value)) {
        el.removeAttribute(attr.name)
      }
    }
  }
  walk(svg)
  const adopted = document.importNode(svg, true) as SVGElement
  adopted.setAttribute('role', 'img')
  adopted.setAttribute('aria-label', label)
  adopted.style.maxWidth = '100%'
  adopted.style.height = 'auto'
  return adopted
}

export const MessageMarkdown = memo(function MessageMarkdown({ content, language }: {
  content: string
  language: Language
}) {
  const root = useRef<HTMLDivElement>(null)
  const doc = useMemo(() => renderMarkdownDocument(content, language), [content, language])
  useEffect(() => {
    const container = root.current!
    let active = true
    // Markdown-it also emits indented code without a fence toolbar.
    const blocks = { ...doc, codeBlocks: [...doc.codeBlocks] }
    const wrappers = new Map<HTMLElement, HTMLElement>()
    container.querySelectorAll('pre > code').forEach(code => {
      const pre = code.parentElement!
      if (pre.closest('.code-block')) return
      const wrap = document.createElement('div')
      const toolbar = document.createElement('div')
      const button = document.createElement('button')
      wrap.className = 'code-block'
      toolbar.className = 'code-toolbar'
      button.type = 'button'
      button.dataset.copyCode = String(blocks.codeBlocks.push(code.textContent ?? '') - 1)
      button.textContent = t(language, 'copy')
      toolbar.append(button)
      pre.replaceWith(wrap)
      wrap.append(toolbar, pre)
      wrappers.set(wrap, pre)
    })
    highlight(container)
    container.querySelectorAll<HTMLElement>('figure[data-mermaid]').forEach(async figure => {
      const source = doc.diagrams[Number(figure.dataset.mermaid)]
      try {
        const svg = await renderMermaid(source)
        if (!active) return
        const node = mountSanitizedSvg(svg, language === 'zh' ? 'Mermaid 图表' : 'Mermaid diagram')
        if (!node) throw new Error('Empty SVG output')
        figure.replaceChildren(node)
      } catch {
        if (!active) return
        const caption = document.createElement('figcaption')
        caption.textContent = language === 'zh' ? '图表解析失败，显示源码' : 'Diagram unavailable. Showing source.'
        const pre = document.createElement('pre')
        pre.textContent = source
        figure.replaceChildren(caption, pre)
      }
    })
    const timers = new Map<HTMLButtonElement, number>()
    async function copy(event: MouseEvent) {
      const button = event.target instanceof Element && event.target.closest<HTMLButtonElement>('button[data-copy-code]')
      if (!button) return
      let feedback: string
      try {
        await copyCodeBlock(blocks, Number(button.dataset.copyCode))
        feedback = language === 'zh' ? '已复制' : 'Copied'
      } catch {
        feedback = language === 'zh' ? '复制失败' : 'Copy failed'
      }
      if (!active) return
      button.textContent = feedback
      window.clearTimeout(timers.get(button))
      timers.set(button, window.setTimeout(() => { button.textContent = t(language, 'copy') }, 1800))
    }
    container.addEventListener('click', copy)
    return () => {
      active = false
      container.removeEventListener('click', copy)
      wrappers.forEach((pre, wrap) => wrap.replaceWith(pre))
      timers.forEach(timer => window.clearTimeout(timer))
    }
  }, [doc, language])

  return <div className="markdown" ref={root} dangerouslySetInnerHTML={{ __html: doc.html }} />
})

export default MessageMarkdown
