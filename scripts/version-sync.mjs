#!/usr/bin/env node
// Validation only: each component owner edits their own manifest.
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
if (process.argv.slice(2).some(x => x !== '--check')) throw new Error('Usage: node scripts/version-sync.mjs --check');
const expected = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8')).version;
const frontend = JSON.parse(fs.readFileSync(path.join(root, 'frontend/package.json'), 'utf8')).version;
const pyproject = fs.readFileSync(path.join(root, 'backend/pyproject.toml'), 'utf8');
const section = pyproject.match(/^\[project\]\s*\n([\s\S]*?)(?=^\[|$(?![\s\S]))/m)?.[1];
const backend = section?.match(/^version\s*=\s*"([^"]+)"/m)?.[1];
let bad = !/^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(expected);
for (const [name, actual] of Object.entries({root: expected, frontend, backend})) {
  console.log(`${actual === expected ? 'OK' : 'FAIL'} ${name}: ${actual ?? '(missing)'}; release ${expected}`);
  bad ||= actual !== expected;
}
for (const name of ['package-lock.json', 'frontend/package-lock.json']) {
  const lock = JSON.parse(fs.readFileSync(path.join(root, name), 'utf8'));
  const ok = lock.version === expected && lock.packages?.['']?.version === expected;
  console.log(`${ok ? 'OK' : 'FAIL'} ${name}: release metadata`);
  bad ||= !ok;
}
process.exitCode = Number(bad);
