const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('../../frontend/node_modules/typescript')

const root = require('node:path').resolve(__dirname, '../..')
const read = path => fs.readFileSync(`${root}/${path}`, 'utf8')

test('Emails is a Settings destination, not a workspace tab', () => {
  const module = { exports: {} }
  const code = ts.transpileModule(read('frontend/src/settings-tabs.ts'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  vm.runInNewContext(code, { module, exports: module.exports, require: () => ({}) })

  assert.ok(module.exports.SETTINGS_TABS.some(tab => tab.id === 'emails' && tab.label === 'Emails'))
  assert.equal(module.exports.asSettingsTab('emails'), 'emails')

  const app = read('frontend/src/App.tsx')
  assert.doesNotMatch(app, /workspace-tabs|emailsOpen|<EmailsTab/)
  assert.match(app, /setSettingsTarget\(\{ tab: 'emails', agentId: agent\.id, emailLoginRequest:/)

  const modal = read('frontend/src/components/settings/SettingsModal.tsx')
  assert.match(modal, /\{ id: 'emails', label: 'Emails' \}/)
  assert.match(modal, /case 'emails'/)
  assert.match(modal, /<EmailsTab/)
})
