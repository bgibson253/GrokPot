/** Browser checks are guidance only; the server remains the validation authority. */
export type ImportSource = { file: File } | { text: string } | { url: string } | { files: File[] }
export function fileFormat(name: string): string | null {
  const lower = name.toLowerCase()
  if (lower === 'skill.md' || lower === 'tool.md') return lower
  if (lower.endsWith('.zip')) return 'zip'
  if (lower.endsWith('.adpkg')) return 'adpkg'
  return null
}
export function validateFile(file: Pick<File, 'name' | 'size'>, formats: string[], maxBytes: number): string | null {
  const format = fileFormat(file.name)
  if (!format || !formats.includes(format)) return `Unsupported file. Choose ${formats.join(', ')}.`
  if (!file.size) return 'This file is empty. Choose a file with content.'
  if (file.size > maxBytes) return `File is too large. Maximum upload size is ${Math.floor(maxBytes / 1024 / 1024)} MB.`
  return null
}
export function validateUrl(value: string): string | null {
  try {
    const url = new URL(value)
    if (url.protocol !== 'https:' || (url.port && url.port !== '443') || url.username || url.password) throw new Error()
    return null
  } catch { return 'Enter a public HTTPS URL without credentials on port 443.' }
}
export function sourceLabel(source: ImportSource): string {
  if ('files' in source) return `Selected folder (${source.files.length} files)`
  if ('file' in source) return source.file.name
  if ('url' in source) return source.url
  return 'Pasted Markdown'
}

/** A convenience hint only; the server validates and the user reviews the detected kind. */
export function descriptorFilename(text: string): 'SKILL.md' | 'TOOL.md' {
  const frontmatter = text.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1] ?? ''
  return /^kind\s*:/m.test(frontmatter) ? 'TOOL.md' : 'SKILL.md'
}
