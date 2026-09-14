import { Marked } from 'marked'

const escape = (text: string): string => text.replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[c]!)

function safeUrl(href: string, image = false): string | null {
  try {
    const url = new URL(href, 'https://markdown.invalid/')
    if (!['http:', 'https:', ...(image ? [] : ['mailto:'])].includes(url.protocol)) return null
    if (url.username || url.password) return null
    return escape(href)
  } catch {
    return null
  }
}

// Render Markdown only. Raw HTML is displayed as text, never parsed into the
// application's privileged DOM. Use a private parser so other views cannot
// change this policy through marked's global options.
const markdown = new Marked({
  gfm: true,
  breaks: false,
  renderer: {
    html: html => escape(html),
    // Marked leaves text inside raw HTML blocks unescaped. Cover those tokens
    // too, preserving entities already escaped by the normal tokenizer.
    text: text => text.replace(/</g, '&lt;').replace(/>/g, '&gt;'),
    link(href, title, text) {
      const url = safeUrl(href)
      if (url === null) return text
      return `<a href="${url}"${title ? ` title="${escape(title)}"` : ''} rel="noopener noreferrer">${text}</a>`
    },
    image(href, title, text) {
      const url = safeUrl(href, true)
      if (url === null) return escape(text)
      return `<img src="${url}" alt="${escape(text)}"${title ? ` title="${escape(title)}"` : ''} loading="lazy" referrerpolicy="no-referrer">`
    },
  },
})

export function renderMarkdown(source: string): string {
  return markdown.parse(source, { async: false }) as string
}
