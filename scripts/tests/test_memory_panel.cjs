const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')

const panel = fs.readFileSync(require.resolve('../../frontend/src/components/MemoryPanel.tsx'), 'utf8')
const card = fs.readFileSync(require.resolve('../../frontend/src/components/AgentCard.tsx'), 'utf8')

test('focused agents count every memory scope they can recall', () => {
  assert.match(card, /const scopes = \['global'\]/)
  assert.match(card, /scopes\.push\(`project:\$\{agent\.project_id\}`\)/)
  assert.match(card, /scopes\.push\(`agent:\$\{agent\.id\}`\)/)
  assert.match(card, /readScopes=\{readableMemoryScopes\}/)
  assert.match(card, /label="Available memory"/)

  assert.match(panel, /Promise\.all\(/)
  assert.ok(panel.includes("visibleScopesKey.split('\\u0000')"))
  assert.match(panel, /const unique = new Map<number, Memory>\(\)/)
  assert.match(panel, /Includes global, project, and agent-specific memories available to this agent/)
  assert.match(panel, /<span>\{m\.scope\}<\/span>/)
})
