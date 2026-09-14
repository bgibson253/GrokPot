'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

const compiled = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../../frontend/src/markdown.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText
const moduleValue = { exports: {} }
vm.runInNewContext(compiled, {
  exports: moduleValue.exports, module: moduleValue, URL,
  require: name => { assert.equal(name, 'marked'); return require('../../frontend/node_modules/marked') },
})
const { renderMarkdown } = moduleValue.exports

test('Markdown preserves normal formatting and encodes link attribute values', () => {
  const html = renderMarkdown('# Heading\n\n**Bold** and *emphasis*.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n[Link](https://example.com/?a=1&b=2 "Title")\n\n```html\n<img onerror=bad()>\n```')
  for (const expected of ['<h1>Heading</h1>', '<strong>Bold</strong>', '<em>emphasis</em>', '<table>', 'href="https://example.com/?a=1&amp;b=2"', '&lt;img onerror=bad()&gt;']) assert.ok(html.includes(expected), html)
})

test('Markdown raw HTML cannot create scripts, events, frames, forms or foreign markup', () => {
  const payloads = [
    '<img src=x onerror=alert(1)>', '<svg/onload=alert(1)>',
    '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
    '<form action="https://attacker.test"><input autofocus onfocus=alert(1)></form>',
    '<math><mtext><table><mglyph><style><!--</style><img title="--><img src=x onerror=alert(1)>">',
    'before <script>var x = "<img src=x onerror=alert(1)>"</script> after',
    'before <code>hello <img src=x onerror=alert(1)></code> after',
    '<style>body {display:none}</style>', '<meta http-equiv=refresh content="0;url=https://attacker.test">',
    '<object data="data:text/html,<script>alert(1)</script>">',
  ]
  for (const payload of payloads) {
    const html = renderMarkdown(payload)
    assert.doesNotMatch(html, /<(?:script|svg|iframe|form|input|math|img|style|meta|object)\b/i, html)
  }
})

test('Markdown rejects executable URLs and safely quotes entity and attribute payloads', () => {
  for (const url of ['javascript:alert%281%29', 'JaVaScRiPt:alert%281%29', 'data:text/html,evil', 'file:///etc/passwd', 'vbscript:evil']) {
    assert.doesNotMatch(renderMarkdown(`[click](${url})`), /<a\b/, url)
    assert.doesNotMatch(renderMarkdown(`![image](${url})`), /<img\b/, url)
  }
  // & must be escaped so the HTML parser cannot turn &colon; into a protocol separator.
  assert.match(renderMarkdown('[x](javascript&colon;alert%281%29)'), /javascript&amp;colon;/)
  assert.doesNotMatch(renderMarkdown('[x](https://example.com "\" onmouseover=bad")'), /" onmouseover=/)
  assert.match(renderMarkdown('[safe](mailto:someone@example.com)'), /href="mailto:/)
})

function desktop() {
  const events = {}, handlers = {}, opened = [], permission = {}, menus = []
  let options
  const contents = {
    mainFrame: { url: 'http://127.0.0.1:8765/' },
    on: (name, callback) => { events[name] = callback },
    setWindowOpenHandler: callback => { events.open = callback },
    getURL: () => contents.mainFrame.url,
  }
  const app = { isPackaged: false, getPath: () => '/fixture', setPath() {}, setName() {}, getVersion: () => '0.5.0',
    whenReady: () => ({ then() {} }), on() {} }
  const modules = {
    electron: { app, BrowserWindow: function(opts) { options = opts; return {
      webContents: contents, on() {}, setTitle() {}, loadURL: async () => {},
    } }, ipcMain: { handle: (name, fn) => { handlers[name] = fn } },
    session: { defaultSession: {
      setPermissionRequestHandler: fn => { permission.request = fn },
      setPermissionCheckHandler: fn => { permission.check = fn },
    } }, shell: { openExternal: async url => { opened.push(url) } },
    Menu: { buildFromTemplate: items => { menus.push(items); return { popup() {} } } },
    },
    'node:child_process': {}, 'node:fs': {}, 'node:http': {}, 'node:path': path,
    './speech': { installSpeech() {} },
  }
  const context = vm.createContext({ require: name => modules[name], URL, Set, __dirname: '/fixture/electron',
    process: { env: {}, platform: 'darwin', on() {} }, console: { log() {} }, setTimeout, clearTimeout })
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../electron/main.js'), 'utf8'), context)
  vm.runInContext("createWindow('http://127.0.0.1:8765/'); installMediaPermissions()", context)
  return { events, handlers, opened, permission, menus, contents, options }
}

test('Desktop sandbox is enabled and navigation rejects deceptive URLs and local files', () => {
  const h = desktop()
  assert.equal(h.options.webPreferences.sandbox, true)
  for (const url of ['http://127.0.0.1:87650/', 'http://127.0.0.1:8765@attacker.test/',
    'http://localhost:5173.attacker.test/', 'file:///tmp/evil.html', 'data:text/html,evil', 'javascript:alert(1)']) {
    let prevented = false
    h.events['will-navigate']({ preventDefault: () => { prevented = true } }, url)
    assert.ok(prevented, url)
  }
  let prevented = false
  h.events['will-navigate']({ preventDefault: () => { prevented = true } }, 'http://127.0.0.1:8765/#settings')
  assert.equal(prevented, false)
  h.events['will-redirect']({ preventDefault: () => { prevented = true } }, 'https://attacker.test/')
  assert.equal(prevented, true)
  prevented = false
  h.events['will-frame-navigate']({ isMainFrame: false, url: 'http://127.0.0.1:8765/', preventDefault: () => { prevented = true } })
  assert.equal(prevented, true)
})

test('Every desktop external-link path refuses file and custom protocol handlers', async () => {
  const h = desktop()
  const event = { sender: h.contents, senderFrame: h.contents.mainFrame }
  for (const url of ['file:///tmp/payload', 'x-apple.systempreferences:evil', 'javascript:evil', 'data:text/html,evil']) {
    assert.equal(await h.handlers['agentdesk:open-external'](event, url), false)
    h.events.open({ url })
    h.events['context-menu']({}, { linkURL: url })
    const item = h.menus.at(-1).find(x => x.label === 'Open link in browser')
    assert.equal(item.enabled, false)
    await item.click()
  }
  assert.deepEqual(h.opened, [])
  assert.equal(await h.handlers['agentdesk:open-external']({ sender: {}, senderFrame: event.senderFrame }, 'https://example.com'), false)
  assert.equal(await h.handlers['agentdesk:open-external']({ sender: h.contents, senderFrame: { url: event.senderFrame.url } }, 'https://example.com'), false)
  assert.equal(await h.handlers['agentdesk:open-external'](event, 'https://example.com'), true)
  assert.deepEqual(h.opened, ['https://example.com/'])
})

test('Desktop permissions are limited to app features at the app origin', () => {
  const h = desktop()
  for (const permission of ['media', 'clipboard-read', 'notifications', 'geolocation', 'midiSysex', 'hid', 'unknown']) {
    assert.equal(h.permission.check(h.contents, permission, 'https://attacker.test', {}), false)
    let allowed
    h.permission.request(h.contents, permission, value => { allowed = value }, { requestingUrl: 'https://attacker.test', mediaTypes: ['video'] })
    assert.equal(allowed, false)
  }
  for (const permission of ['media', 'clipboard-read', 'clipboard-sanitized-write', 'notifications', 'loopback-network']) {
    assert.equal(h.permission.check(h.contents, permission, 'http://127.0.0.1:8765', { mediaTypes: ['video'] }), true)
  }
  assert.equal(h.permission.check(h.contents, 'geolocation', 'http://127.0.0.1:8765', {}), false)
  assert.equal(h.permission.check(h.contents, 'media', 'http://127.0.0.1:8765', { isMainFrame: false }), false)
})
