'use strict'
const fs = require('node:fs')
const path = require('node:path')
const {execFileSync} = require('node:child_process')
module.exports = async context => {
  const root = context.packager.projectDir
  const target = context.electronPlatformName
  const arch = require('builder-util').Arch[context.arch]
  if (target !== process.platform || arch !== process.arch) throw new Error('Package on a native runner matching the target OS and architecture; runtime execution verification is required.')
  const python = require('./python.cjs').findPython(root)
  const resources = context.packager.getResourcesDir(context.appOutDir)
  const bundle = process.env.AGENTDESK_PYTHON_BUNDLE
  if (bundle) {
    execFileSync(python, [path.join(root, 'scripts/runtime_bundle.py'), path.resolve(bundle), '--copy-to', path.join(resources, 'python'), '--execute', '--platform', target, '--arch', arch], {stdio: 'inherit'})
  }
  fs.writeFileSync(path.join(resources, 'release/runtime-mode.json'), JSON.stringify({
    format:1, mode:bundle?'bundled':'external-python-required', platform:target, arch,
    version:context.packager.appInfo.version,
    executable:target === 'linux' ? context.packager.executableName : `${context.packager.appInfo.productFilename}${target === 'win32' ? '.exe' : ''}`,
  }, null, 2)+'\n')
  const asar = require('@electron/asar')
  if (asar.listPackage(path.join(resources, 'app.asar')).some(x=>/^\/(backend|frontend)\//.test(x.replaceAll('\\','/')))) throw new Error('Duplicate backend/frontend content in app.asar')
}
