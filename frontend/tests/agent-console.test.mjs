import test from 'node:test'
import { build } from 'esbuild'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

test('queued instructions remain visible until their user trace arrives, scoped to the selected agent', async () => {
  const result = await build({
    stdin: {
      contents: `
        import React from 'react';
        import { renderToStaticMarkup } from 'react-dom/server';
        import assert from 'node:assert/strict';
        import { AgentConsole } from './src/components/AgentConsole';
        const base = {
          agent: { id: 3, name: 'Engineer', kind: 'lead', status: 'red', paused: false },
          liveTraces: [], onGoToConcierge() {}, projectName: 'Fixture',
          tasks: [
            { id: 7, agent_id: 3, title: 'Message from you', instructions: 'Preserved queued prompt', status: 'queued' },
            { id: 8, agent_id: 99, title: 'Other agent', instructions: 'Other prompt', status: 'queued' },
          ],
        };
        const paused = renderToStaticMarkup(React.createElement(AgentConsole, { ...base, projectPaused: true }));
        assert.ok(paused.includes('Fixture is paused. Resume the project'));
        assert.ok(paused.includes('Preserved queued prompt'));
        assert.ok(!paused.includes('Other prompt'));
        const started = renderToStaticMarkup(React.createElement(AgentConsole, {
          ...base, liveTraces: [{ id: 10, task_id: 7, agent_id: 3, kind: 'user', content: 'Preserved queued prompt' }],
        }));
        assert.equal(started.split('Preserved queued prompt').length - 1, 1);
        assert.ok(!started.includes('data-task-id="7"'));
      `,
      resolveDir: fileURLToPath(new URL('..', import.meta.url)),
      loader: 'tsx',
    },
    bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false,
    // Live websocket state has no server snapshot; this fixture has no stream.
    plugins: [{ name: 'no-live-stream', setup(builder) {
      builder.onResolve({ filter: /\/liveStream$/ }, () => ({ path: 'stream', namespace: 'fixture' }))
      builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({ contents: 'export const useStream = () => null', loader: 'js' }))
    } }],
    define: { 'process.env.NODE_ENV': '"production"' }, logLevel: 'silent',
  })
  execFileSync(process.execPath, ['-'], { input: result.outputFiles[0].text, encoding: 'utf8' })
})
