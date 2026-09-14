'use strict'
// Shared, shell-free Python selection for developer commands and release hooks.
const fs = require('node:fs')
const path = require('node:path')
const { spawnSync } = require('node:child_process')
function findPython(root, platform = process.platform, env = process.env) {
  const override = (env.AGENTDESK_PYTHON || '').trim()
  const candidates = override ? [override] : [
    path.join(root, 'backend', '.venv', platform === 'win32' ? 'Scripts' : 'bin', platform === 'win32' ? 'python.exe' : 'python'),
    ...(platform === 'win32' ? ['python', 'python3'] : ['python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3']),
  ]
  for (const candidate of candidates) {
    if (path.isAbsolute(candidate) && !fs.existsSync(candidate)) continue
    const result = spawnSync(candidate, ['-c', 'import sys; sys.exit(sys.version_info < (3,10))'], { stdio: 'ignore', windowsHide: true })
    if (!result.error && result.status === 0) return candidate
  }
  throw new Error('Python 3.10+ is required. Set AGENTDESK_PYTHON to a Python executable (one path, no arguments).')
}
module.exports = { findPython }
if (require.main === module) {
  try {
    const result = spawnSync(findPython(path.resolve(__dirname, '..')), process.argv.slice(2), {
      stdio: 'inherit', windowsHide: true, env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
    })
    if (result.error) throw result.error
    process.exitCode = result.status ?? 1
  } catch (error) { console.error(error.message); process.exitCode = 1 }
}
