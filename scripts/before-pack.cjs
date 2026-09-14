'use strict'
const fs = require('node:fs')
const path = require('node:path')
const {execFileSync} = require('node:child_process')
module.exports = async context => {
  const root = context.packager.projectDir
  const target = context.electronPlatformName
  const arch = require('builder-util').Arch[context.arch]
  if (target !== process.platform || arch !== process.arch) throw new Error('Package on a native runner matching the target OS and architecture; runtime execution verification is required.')
  if (target === 'darwin') {
    for (const name of ['whisper-cli', 'ggml-small.en-q5_1.bin', 'LICENSE']) {
      if (!fs.existsSync(path.join(root, 'native/whisper', name))) throw new Error('Run npm run setup:voice before packaging')
    }
  }
  const python = require('./python.cjs').findPython(root)
  if (target === 'darwin' && !fs.existsSync(path.join(root, 'native/bin/agentdesk-speech'))) throw new Error('Run npm run build:speech before packaging')
  execFileSync(process.execPath, [path.join(root, 'scripts/release-config.mjs')], {stdio: 'inherit'})
  execFileSync(process.execPath, [path.join(root, 'scripts/version-sync.mjs'), '--check'], {stdio: 'inherit'})
  execFileSync(python, [path.join(root, 'scripts/release_seed.py'), 'verify', '--input', path.join(root, 'release-input')], {stdio:'inherit'})
  if (!process.env.AGENTDESK_PYTHON_BUNDLE && process.env.AGENTDESK_EXTERNAL_PYTHON !== '1') {
    throw new Error('Release needs AGENTDESK_PYTHON_BUNDLE pointing to a verified relocatable runtime. For a documented external-Python developer build only, set AGENTDESK_EXTERNAL_PYTHON=1.')
  }
  if (!fs.existsSync(path.join(root, 'frontend/dist/index.html'))) throw new Error('Run npm run build before packaging')
}
