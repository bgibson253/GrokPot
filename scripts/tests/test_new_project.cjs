const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '../..')
const read = file => fs.readFileSync(path.join(root, file), 'utf8')

test('every New project entry point opens the guided creator instead of browser prompts', () => {
  const app = read('frontend/src/App.tsx')
  assert.match(app, /const newProject = useCallback\(\(\) => \{[\s\S]*setNewProjectOpen\(true\)/)
  assert.match(app, /<NewProjectDialog/)
  assert.doesNotMatch(app, /window\.prompt\(['"`]Project name/)
  assert.match(app, /newProject: \(\) => void newProject\(\)/)
  assert.match(app, /onClick=\{newProject\}/)
})

test('the guided creator previews exact skills and tools and walks website connections', () => {
  const dialog = read('frontend/src/components/NewProjectDialog.tsx')
  assert.match(dialog, /api\.projectStarters\(\)/)
  assert.match(dialog, /api\.createGuidedProject\(request\)/)
  assert.match(dialog, /Skills are attached automatically/)
  assert.match(dialog, /planned toolkit becomes available as its services are connected/)
  assert.match(dialog, /Set up GitHub/)
  assert.match(dialog, /Set up Vercel/)
  assert.match(dialog, /Create and link a Vercel project/)
  assert.match(dialog, /repo_url: repo\.trim\(\)/)

  const api = read('frontend/src/api.ts')
  assert.match(api, /projectStarters: \(\) => get<ProjectStarter\[]>\('\/api\/project-starters'\)/)
  assert.match(api, /createGuidedProject: \(body: GuidedProjectCreate\) => post<Project & \{ social_note\?: string \}>\('\/api\/projects', body\)/)
})
