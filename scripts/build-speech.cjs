'use strict'
const { execFileSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
if (process.platform === 'darwin') {
  const root = path.resolve(__dirname, '..')
  const out = path.join(root, 'native/bin')
  fs.mkdirSync(out, { recursive: true })
  execFileSync('xcrun', ['swiftc', '-module-cache-path', path.join(root, 'native/.module-cache'), '-O', '-target', `${process.arch === 'arm64' ? 'arm64' : 'x86_64'}-apple-macosx13.0`,
    path.join(root, 'native/speech/main.swift'), '-o', path.join(out, 'agentdesk-speech'),
    '-Xlinker', '-sectcreate', '-Xlinker', '__TEXT', '-Xlinker', '__info_plist', '-Xlinker', path.join(root, 'native/speech/Info.plist')], { stdio: 'inherit' })
}
