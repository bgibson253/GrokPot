'use strict'
// Filesystem-only check: requiring Electron can trigger a network download.
const fs = require('node:fs')
const path = require('node:path')

function check(root, platform = process.platform) {
  const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))
  const directory = path.join(root, 'node_modules/electron')
  const installed = JSON.parse(fs.readFileSync(path.join(directory, 'package.json'), 'utf8'))
  if (installed.version !== pkg.devDependencies.electron) throw new Error('Electron package version does not match the exact pin')
  const executables = {darwin:'Electron.app/Contents/MacOS/Electron', linux:'electron', win32:'electron.exe'}
  const executable = executables[platform]
  if (!executable) throw new Error(`Unsupported Electron platform: ${platform}`)
  const recorded = fs.readFileSync(path.join(directory, 'path.txt'), 'utf8').trim()
  if (recorded !== executable) throw new Error('Electron executable path does not match this platform')
  const version = fs.readFileSync(path.join(directory, 'dist/version'), 'utf8').trim().replace(/^v/, '')
  if (version !== installed.version) throw new Error('Electron binary version does not match the installed package')
  const binary = path.join(directory, 'dist', executable)
  if (!fs.statSync(binary).isFile()) throw new Error('Electron binary is not a regular file')
  fs.accessSync(binary, platform === 'win32' ? fs.constants.F_OK : fs.constants.X_OK)
  return installed.version
}

module.exports = {check}
if (require.main === module) {
  try {
    console.log(`Electron ${check(path.resolve(__dirname, '..'))} files present (runtime not launched).`)
  } catch (error) {
    console.error(`Electron file check failed: ${error.message}. Run bash setup-mac.sh to install the pinned binary.`)
    process.exitCode = 1
  }
}
