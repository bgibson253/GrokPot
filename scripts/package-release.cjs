'use strict'
// Native build entry point. Public signing is an explicit mode; never publishes.
const fs = require('node:fs')
const path = require('node:path')
const { spawnSync } = require('node:child_process')
const { findPython } = require('./python.cjs')
const root = path.resolve(__dirname, '..')
function main() {
  const args = process.argv.slice(2)
  if (args.some(arg => !['--signed', '--mac', '--linux', '--win', '--dir'].includes(arg))) throw new Error('Use --signed, --dir and/or the native --mac/--linux/--win target')
  const signed = args.includes('--signed')
  const target = { darwin: '--mac', linux: '--linux', win32: '--win' }[process.platform]
  if (!target || args.some(arg => ['--mac', '--linux', '--win'].includes(arg) && arg !== target)) throw new Error('Build on a matching native OS')
  const bundle = process.env.AGENTDESK_PYTHON_BUNDLE || path.join(root, '.release-work/python')
  if (!fs.existsSync(path.join(bundle, 'RUNTIME.json'))) throw new Error('Run npm run release:runtime first, or supply AGENTDESK_PYTHON_BUNDLE')
  if (signed && process.platform === 'darwin') {
    const certificate = process.env.CSC_LINK || process.env.CSC_NAME
    const notarization = (process.env.APPLE_ID && process.env.APPLE_APP_SPECIFIC_PASSWORD && process.env.APPLE_TEAM_ID) ||
      (process.env.APPLE_API_KEY && process.env.APPLE_API_KEY_ID && process.env.APPLE_API_ISSUER) ||
      (process.env.APPLE_KEYCHAIN && process.env.APPLE_KEYCHAIN_PROFILE)
    if (!certificate || !notarization) throw new Error('Signed macOS release requires Developer ID signing and Apple notarization credentials')
  }
  if (signed && process.platform === 'win32' && !process.env.WIN_CSC_LINK && !process.env.CSC_LINK) throw new Error('Signed Windows release requires WIN_CSC_LINK or CSC_LINK and its certificate password')
  const env = { ...process.env, AGENTDESK_PYTHON_BUNDLE: path.resolve(bundle), AGENTDESK_PUBLIC_RELEASE: signed ? '1' : '0' }
  delete env.AGENTDESK_EXTERNAL_PYTHON
  if (!signed) {
    env.CSC_IDENTITY_AUTO_DISCOVERY = 'false'
    for (const key of Object.keys(env)) {
      if (/^(?:WIN_)?CSC_|^APPLE_(?:ID|APP_SPECIFIC_PASSWORD|TEAM_ID|API_KEY|API_KEY_ID|API_ISSUER|KEYCHAIN|KEYCHAIN_PROFILE)$/.test(key)
        && key !== 'CSC_IDENTITY_AUTO_DISCOVERY') delete env[key]
    }
  }
  const run = (command, argv) => {
    const result = spawnSync(command, argv, {cwd:root, env, stdio:'inherit', windowsHide:true})
    if (result.error) throw result.error
    if (result.status !== 0) throw new Error(`Release preparation command failed (exit ${result.status})`)
  }
  run(findPython(root), [path.join(root, 'scripts/prepare_seed.py')])
  run(process.execPath, [path.join(root, 'scripts/build-speech.cjs')])
  run(process.execPath, [path.join(root, 'frontend/node_modules/typescript/bin/tsc'), '-b', path.join(root, 'frontend')])
  run(process.execPath, [path.join(root, 'frontend/node_modules/vite/bin/vite.js'), 'build', path.join(root, 'frontend')])
  const builder = [require.resolve('electron-builder/cli.js'), target, '--publish', 'never']
  if (args.includes('--dir')) builder.push('--dir')
  if (signed && process.platform !== 'linux') builder.push('-c.forceCodeSigning=true')
  if (!signed && process.platform === 'darwin') builder.push('-c.mac.identity=null', '-c.mac.hardenedRuntime=false', '-c.mac.notarize=false')
  if (!signed && process.platform === 'win32') builder.push('-c.win.signExecutable=false')
  run(process.execPath, builder)
}
if (require.main === module) {
  try { main() } catch (error) { console.error(error.message); process.exitCode = 1 }
}
