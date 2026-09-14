'use strict'

const { app, BrowserWindow, Menu, clipboard, ipcMain, session, shell, systemPreferences } = require('electron')
const { spawn, spawnSync } = require('node:child_process')
const fs = require('node:fs')
const http = require('node:http')
const path = require('node:path')

// Keep Chromium storage in the existing profile across the product rename.
// This preserves saved UI settings and browser sessions on every platform.
app.setPath('userData', process.env.AGENTDESK_RELEASE_SMOKE === '1' && process.env.AGENTDESK_DATA_DIR
  ? path.join(process.env.AGENTDESK_DATA_DIR, 'electron-profile')
  : path.join(app.getPath('appData'), 'AgentDesk'))
app.setName('GrokPot')

const PORT = Number(process.env.AGENTDESK_PORT || 8765)
const BACKEND_URL = `http://127.0.0.1:${PORT}`
const HEALTH_URL = `${BACKEND_URL}/api/health`
const DEV = process.env.AGENTDESK_DEV === '1'
const DEV_URL = process.env.AGENTDESK_DEV_URL || 'http://localhost:5173'
const HEALTH_TIMEOUT_MS = 60_000

/** app root: repo root in dev, resources dir in a packaged build. */
const ROOT = app.isPackaged ? process.resourcesPath : path.join(__dirname, '..')
const BACKEND_DIR = path.join(ROOT, 'backend')

let backend = null
let win = null
let backendLog = ''
/** Set when the child cannot start (or dies) so the wait loop can give up early. */
let backendFailure = null
let booting = false

function log(...args) {
  console.log('[GrokPot]', ...args)
}

function appendLog(chunk) {
  backendLog = (backendLog + chunk).slice(-8000)
}

/** Escape a value before it goes into the error page's HTML. */
function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

function findPython() {
  // An explicit override wins outright, and may be a bare command name that only
  // exists on PATH ("python3.12") rather than a path we can stat.
  const override = (process.env.AGENTDESK_PYTHON || '').trim()
  if (override) {
    if (!override.includes(path.sep) && !override.includes('/')) return override
    try {
      if (fs.existsSync(override)) return override
    } catch {
      /* fall through to the message below */
    }
    appendLog(`AGENTDESK_PYTHON=${override} does not exist — trying it anyway.\n`)
    return override
  }
  for (const c of [
    path.join(ROOT, 'python', ...(process.platform === 'win32' ? ['python.exe'] : ['bin', 'python3'])),
    path.join(BACKEND_DIR, '.venv', ...(process.platform === 'win32' ? ['Scripts', 'python.exe'] : ['bin', 'python'])),
  ]) {
    try {
      if (fs.existsSync(c)) return c
    } catch {
      /* ignore */
    }
  }
  return process.platform === 'win32' ? 'python' : 'python3'
}

function startBackend() {
  const python = findPython()
  backendFailure = null
  if (!fs.existsSync(BACKEND_DIR)) {
    backendFailure = `The backend folder is missing (looked in <code>${esc(BACKEND_DIR)}</code>).`
    appendLog(`${backendFailure}\n`)
    return
  }
  log('starting backend:', python, '-m agentdesk --port', PORT, 'cwd', BACKEND_DIR)
  try {
    backend = spawn(python, ['-m', 'agentdesk', '--port', String(PORT)], {
      cwd: BACKEND_DIR,
      env: { ...process.env, PYTHONUNBUFFERED: '1', PYTHONDONTWRITEBYTECODE: '1', PYTHONNOUSERSITE: '1', PYTHONPATH: BACKEND_DIR },
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })
  } catch (err) {
    backendFailure = `Could not run <code>${esc(python)}</code>: ${esc(err && err.message)}`
    appendLog(`failed to spawn ${python}: ${err && err.message}\n`)
    log('spawn failed', err)
    return
  }

  backend.stdout.on('data', (d) => {
    const s = d.toString()
    appendLog(s)
    process.stdout.write(`[backend] ${s}`)
  })
  backend.stderr.on('data', (d) => {
    const s = d.toString()
    appendLog(s)
    process.stderr.write(`[backend] ${s}`)
  })
  // ENOENT for a missing interpreter arrives here, asynchronously: without
  // recording it the app sat on a blank screen for the full 60s health timeout.
  backend.on('error', (err) => {
    const code = err && err.code
    backendFailure =
      code === 'ENOENT'
        ? `Python was not found — <code>${esc(python)}</code> is not on the PATH.`
        : `The backend process failed to start: ${esc(err && err.message)}`
    appendLog(`backend process error: ${err && err.message}\n`)
    log('backend error', err)
  })
  backend.on('exit', (code, signal) => {
    log('backend exited', code, signal)
    appendLog(`backend exited with code=${code} signal=${signal}\n`)
    backend = null
    if (code !== 0 && code !== null && !backendFailure) {
      backendFailure = `The backend exited immediately with code ${esc(code)}. Its output is below.`
    }
  })
}

/** Idempotent: SIGTERM now, SIGKILL if it is still there a few seconds later. */
function stopBackend() {
  if (!backend) return
  const child = backend
  backend = null
  if (process.platform === 'win32' && Number.isInteger(child.pid) && child.pid > 0) {
    // Windows SIGTERM terminates only Python, leaving provider/browser children.
    // Wait for this owned tree to exit before Electron finishes quitting.
    const result = spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
      stdio: 'ignore', windowsHide: true, timeout: 10_000,
    })
    if (!result.error && result.status === 0) return
  }
  try {
    child.kill('SIGTERM')
  } catch {
    /* ignore */
  }
  const hard = setTimeout(() => {
    try {
      child.kill('SIGKILL')
    } catch {
      /* ignore */
    }
  }, 3000)
  // Never let the escalation timer hold the app open during quit.
  if (typeof hard.unref === 'function') hard.unref()
  child.once('exit', () => clearTimeout(hard))
}

/**
 * Compared against the running backend's `/api/health` version to decide whether
 * an instance on this port is ours or stale. `app.getVersion()` reads the packaged
 * app's own package.json, so it works inside app.asar without a path guess.
 */
const APP_VERSION = (() => {
  try {
    return app.getVersion() || '0'
  } catch {
    return '0'
  }
})()

/** Resolve to the /api/health JSON, or null when the backend is not answering. */
function fetchHealth() {
  return new Promise((resolve) => {
    const req = http.get(HEALTH_URL, { timeout: 2000 }, (res) => {
      let body = ''
      res.on('data', (d) => (body += d))
      res.on('end', () => {
        if (res.statusCode !== 200) return resolve(null)
        try {
          resolve(JSON.parse(body))
        } catch {
          resolve({})
        }
      })
    })
    req.on('error', () => resolve(null))
    req.on('timeout', () => {
      req.destroy()
      resolve(null)
    })
  })
}

function postJson(pathname, payload) {
  return new Promise((resolve) => {
    const data = JSON.stringify(payload || {})
    const req = http.request(
      { host: '127.0.0.1', port: PORT, path: pathname, method: 'POST', timeout: 3000,
        headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(data) } },
      (res) => { res.resume(); resolve(res.statusCode) },
    )
    req.on('error', () => resolve(null))
    req.on('timeout', () => { req.destroy(); resolve(null) })
    req.end(data)
  })
}

function pingHealth() {
  return new Promise((resolve) => {
    const req = http.get(HEALTH_URL, { timeout: 2000 }, (res) => {
      res.resume()
      resolve(res.statusCode === 200)
    })
    req.on('error', () => resolve(false))
    req.on('timeout', () => {
      req.destroy()
      resolve(false)
    })
  })
}

async function waitForBackend(timeoutMs = HEALTH_TIMEOUT_MS) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (await pingHealth()) return true
    // No point waiting out the timeout once the child is known to be gone.
    if (backendFailure) return false
    await new Promise((r) => setTimeout(r, 500))
  }
  return false
}

function errorPage(message) {
  const logHtml = backendLog ? esc(backendLog) : '(no backend output)'
  const python = process.platform === 'win32' ? 'python' : 'python3'
  const venvPython = process.platform === 'win32' ? 'backend\\.venv\\Scripts\\python.exe' : 'backend/.venv/bin/python'
  const html = `<!doctype html><html><head><meta charset="utf-8"><title>GrokPot — backend not running</title>
<style>
  body{background:#0d1014;color:#dfe6ee;font:14px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;margin:0;padding:36px}
  h1{font-size:19px;margin:0 0 8px}
  p{color:#97a4b4;max-width:70ch}
  code,pre{font-family:ui-monospace,Menlo,monospace;font-size:12px}
  pre{background:#12171d;border:1px solid #232d3a;border-radius:6px;padding:10px;overflow:auto;max-height:40vh;color:#c6d0dc}
  ol{color:#97a4b4;max-width:70ch}
</style></head><body>
<h1>GrokPot could not start its backend</h1>
<p>${message}</p>
<ol>
  <li>Create the virtualenv: <code>${python} -m venv backend/.venv</code></li>
  <li>Install dependencies: <code>${venvPython} -m pip install -r backend/requirements.txt</code></li>
  <li>Or point GrokPot at a Python with <code>AGENTDESK_PYTHON (the full path to its executable)</code></li>
  <li>Try it manually: <code>cd backend &amp;&amp; python -m agentdesk --port ${PORT}</code></li>
</ol>
<h2 style="font-size:14px">Backend output</h2>
<pre>${logHtml}</pre>
</body></html>`
  return `data:text/html;charset=utf-8,${encodeURIComponent(html)}`
}

function createWindow(url) {
  if (win && !win.isDestroyed()) {
    win.focus()
    return win
  }
  win = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    title: 'GrokPot',
    backgroundColor: '#0d1014',
    autoHideMenuBar: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  win.setTitle('GrokPot')
  win.on('closed', () => {
    win = null
  })
  // External links open in the user's browser, not in the app window.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    void openExternal(target)
    return { action: 'deny' }
  })
  // Compare parsed origins, never URL prefixes (which accept lookalike hosts,
  // userinfo and ports). Block file/data/custom protocols as well.
  win.webContents.on('will-navigate', (event, target) => {
    if (!isAppUrl(target)) {
      event.preventDefault()
      void openExternal(target)
    }
  })
  win.webContents.on('will-redirect', (event, target) => {
    if (!isAppUrl(target)) event.preventDefault()
  })
  win.webContents.on('will-frame-navigate', event => {
    if (!event.isMainFrame || !isAppUrl(event.url)) event.preventDefault()
  })
  win.webContents.on('will-attach-webview', event => event.preventDefault())
  installContextMenu(win)
  if (process.env.AGENTDESK_RELEASE_SMOKE === '1') {
    const smokeWindow = win
    smokeWindow.webContents.once('did-finish-load', async () => {
      if (!isAppUrl(smokeWindow.webContents.getURL())) return
      try {
        for (let attempt = 0; attempt < 100; attempt++) {
          if (smokeWindow.isDestroyed()) return
          const rendered = await smokeWindow.webContents.executeJavaScript("Boolean(document.getElementById('root')?.childElementCount)")
          if (rendered) { log('GROKPOT_RELEASE_UI_READY'); return }
          await new Promise(resolve => setTimeout(resolve, 100))
        }
      } catch (error) { log('release renderer check failed:', error.message) }
    })
  }
  void win.loadURL(url)
  if (DEV) win.webContents.openDevTools({ mode: 'detach' })
  return win
}

/**
 * Electron has no right-click menu of its own, so without this a right-click
 * anywhere did nothing. Any highlighted text can be copied, inputs get the
 * full edit set, and links can be copied or opened in the system browser.
 * The tree's own menu (agent/project actions) is drawn by the renderer; it
 * steps aside whenever text is selected so this one shows instead.
 */
function installContextMenu(target) {
  target.webContents.on('context-menu', (_event, params) => {
    const hasSelection = Boolean(params.selectionText && params.selectionText.trim())
    const items = []
    if (params.linkURL) {
      items.push(
        { label: 'Open link in browser', enabled: externalUrl(params.linkURL) !== null, click: () => void openExternal(params.linkURL) },
        { label: 'Copy link', click: async () => {
          try { await clipboard.writeText(params.linkURL) }
          catch (error) { log('could not copy link:', error.message) }
        } },
        { type: 'separator' },
      )
    }
    if (params.isEditable) {
      items.push(
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut', enabled: hasSelection },
        { role: 'copy', enabled: hasSelection },
        { role: 'paste' },
        { role: 'selectAll' },
      )
    } else {
      items.push(
        { role: 'copy', enabled: hasSelection },
        { label: 'Select All', click: () => void selectContextSection(target, params.x, params.y) },
      )
    }
    if (DEV) items.push({ type: 'separator' }, { role: 'toggleDevTools' })
    Menu.buildFromTemplate(items).popup({ window: target })
  })
}

/**
 * Select the portion of the renderer that was right-clicked. Native Electron's
 * selectAll role targets the whole webContents for read-only text, which made a
 * Select All inside chat highlight the tree, workspace and chat together.
 * Prefer the individual chat/transcript entry's message body under the pointer,
 * excluding its sender/result heading and timestamp. Entries without a distinct
 * body remain selectable as a whole. Then try explicit scopes, ARIA content
 * regions, and finally the app's semantic columns.
 * Deliberately never fall back to document.body.
 */
function selectContextSection(target, x, y) {
  const point = JSON.stringify([Number(x) || 0, Number(y) || 0])
  const source = `(() => {
    const [x, y] = ${point}
    const hit = document.elementFromPoint(x, y)
    const entry = hit && hit.closest('.msg, .tr, .act, .tr-wrap, .run-trace')
    const scope = entry
      ? entry.querySelector(':scope > .msg-body, :scope > .tr-body') || entry
      : hit && hit.closest('[data-select-all-scope], [role="log"], [role="dialog"], article, section, main, aside, nav')
    if (!scope) return false
    const range = document.createRange()
    range.selectNodeContents(scope)
    const selection = window.getSelection()
    if (!selection) return false
    selection.removeAllRanges()
    selection.addRange(range)
    return true
  })()`
  return target.webContents.executeJavaScript(source).catch((error) => {
    log('could not select context section:', error.message)
    return false
  })
}

/** True for IPC from the app's own main frame at the served origin. */
function trustedEvent(event) {
  if (!win || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) return false
  try { return isAppUrl(event.senderFrame.url) }
  catch { return false }
}

function appOrigin() {
  try { return new URL(DEV ? DEV_URL : BACKEND_URL).origin } catch { return '' }
}

function isAppUrl(target) {
  try {
    const url = new URL(target)
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password && url.origin === appOrigin()
  } catch { return false }
}

function externalUrl(target) {
  if (typeof target !== 'string' || /[\u0000-\u001f\u007f]/.test(target)) return null
  try {
    const url = new URL(target)
    if (!['http:', 'https:', 'mailto:'].includes(url.protocol) || url.username || url.password) return null
    return url.href
  } catch { return null }
}

async function openExternal(target) {
  const url = externalUrl(target)
  if (url === null) return false
  try { await shell.openExternal(url); return true }
  catch { log('could not open external link'); return false }
}

require('./speech').installSpeech({ ipcMain, app, root: ROOT, trusted: trustedEvent })

/**
 * Camera (and any future getUserMedia) access: only the app's own window at its own
 * origin may open a capture device, and only for camera/microphone — Chromium's
 * default in Electron is to grant every web permission to every frame. Other
 * capabilities stay denied unless the application explicitly uses them.
 */
function installMediaPermissions() {
  const isApp = (contents, origin) => !!win && contents === win.webContents && origin === appOrigin()
  const appPermissions = new Set(['clipboard-read', 'clipboard-sanitized-write', 'notifications',
    'local-network', 'local-network-access', 'loopback-network'])
  const mediaOk = (details) => {
    const types = (details && details.mediaTypes) || []
    return types.every((type) => type === 'video' || type === 'audio')
  }
  session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) => {
    const origin = (() => { try { return new URL((details && details.requestingUrl) || contents.getURL()).origin } catch { return '' } })()
    const allowed = isApp(contents, origin) && details?.isMainFrame !== false &&
      (permission === 'media' ? mediaOk(details) : appPermissions.has(permission))
    if (!allowed) log('refused media permission for', origin || '(unknown origin)')
    callback(allowed)
  })
  session.defaultSession.setPermissionCheckHandler((contents, permission, requestingOrigin, details) => {
    let origin = ''
    try { origin = new URL(requestingOrigin || (contents && contents.getURL()) || '').origin } catch { /* denied below */ }
    return !!contents && isApp(contents, origin) && details?.isMainFrame !== false &&
      (permission === 'media' ? mediaOk(details) : appPermissions.has(permission))
  })
}

/**
 * macOS asks the user for the camera once per app; the renderer calls this before
 * `getUserMedia` so a denial can be explained (with a way to the setting) instead of
 * looking like a broken button. Returns the TCC status word.
 */
ipcMain.handle('agentdesk:camera-access', async (event) => {
  if (!trustedEvent(event)) throw new Error('Camera access is unavailable.')
  if (process.platform !== 'darwin') return 'granted'
  try {
    let status = systemPreferences.getMediaAccessStatus('camera')
    if (status === 'not-determined') status = (await systemPreferences.askForMediaAccess('camera')) ? 'granted' : 'denied'
    return status
  } catch (error) {
    log('camera access check failed:', error && error.message)
    return 'unknown'
  }
})

ipcMain.handle('agentdesk:camera-settings', async (event) => {
  if (!trustedEvent(event) || process.platform !== 'darwin') return false
  await shell.openExternal('x-apple.systempreferences:com.apple.preference.security?Privacy_Camera')
  return true
})

ipcMain.handle('agentdesk:open-external', async (event, target) => {
  if (!trustedEvent(event)) return false
  return openExternal(target)
})

async function boot() {
  // `activate` can fire while the first boot is still waiting on the health check;
  // without this the app spawns a second backend and opens a second window.
  if (booting) return
  booting = true
  try {
    await bootOnce()
  } finally {
    booting = false
  }
}

async function bootOnce() {
  let alreadyRunning = false
  const health = await fetchHealth()
  if (health) {
    // A release smoke must never reuse or stop an unrelated running backend.
    if (process.env.AGENTDESK_RELEASE_SMOKE === '1') {
      log('release smoke refused an occupied backend port', PORT)
      app.exit(2)
      return
    }
    const theirs = String(health.version || '?')
    if (theirs === APP_VERSION) {
      alreadyRunning = true
      log('backend', theirs, 'already running on', PORT, '— reusing it')
    } else {
      log('stale backend', theirs, 'on port', PORT, '(app is', APP_VERSION + ') — asking it to exit')
      await postJson('/api/system/shutdown')
      for (let i = 0; i < 20 && (await pingHealth()); i++) await new Promise((r) => setTimeout(r, 250))
      if (await pingHealth()) {
        log('old backend did not exit; reusing it anyway')
        alreadyRunning = true
      }
    }
  }
  if (!alreadyRunning) startBackend()

  const ok = alreadyRunning || (await waitForBackend())
  if (!ok) {
    createWindow(
      errorPage(
        backendFailure ||
          `The backend did not answer <code>${HEALTH_URL}</code> within ${HEALTH_TIMEOUT_MS / 1000} seconds.`,
      ),
    )
    return
  }
  createWindow(DEV ? DEV_URL : BACKEND_URL)
}

app.whenReady().then(() => {
  installMediaPermissions()
  void boot()
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) void boot()
  })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

app.on('before-quit', stopBackend)
app.on('will-quit', stopBackend)
process.on('exit', stopBackend)
process.on('SIGINT', () => {
  stopBackend()
  app.quit()
})
process.on('SIGTERM', () => {
  stopBackend()
  app.quit()
})
