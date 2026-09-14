#!/usr/bin/env node
// SHA-256 of sorted records path + NUL + per-file hex digest + LF. No network.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {fileURLToPath} from 'node:url';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const hash = data => crypto.createHash('sha256').update(data).digest('hex');
export function inventory(dir) {
  if (!fs.lstatSync(dir).isDirectory() || fs.lstatSync(dir).isSymbolicLink()) throw new Error('Skill root must be a real directory');
  const entries = {};
  function walk(base) {
    for (const entry of fs.readdirSync(base, {withFileTypes: true}).sort((a,b)=>a.name<b.name?-1:a.name>b.name?1:0)) {
      const full = path.join(base, entry.name);
      if (entry.isSymbolicLink()) throw new Error('Skill bundle symlinks are forbidden');
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile()) entries[path.relative(dir, full).split(path.sep).join('/')] = hash(fs.readFileSync(full));
      else throw new Error('Unexpected skill bundle entry');
    }
  }
  walk(dir);
  const files = Object.fromEntries(Object.keys(entries).sort().map(k=>[k,entries[k]]));
  return {files, computedHash: hash(Object.entries(files).map(([p,h])=>`${p}\0${h}\n`).join(''))};
}
function main() {
  if (process.argv.length > 2) throw new Error('Usage: node scripts/skills-verify.mjs');
  const lock = JSON.parse(fs.readFileSync(path.join(root, 'skills-lock.json'), 'utf8'));
  if (lock.version !== 2 || lock.algorithm !== 'sha256-path-nul-filehash-lf-v1') throw new Error('Unsupported skills lock format');
  const skillRoot = path.join(root, '.agents/skills');
  const dirs = fs.existsSync(skillRoot) ? fs.readdirSync(skillRoot).sort() : [];
  if (JSON.stringify(dirs) !== JSON.stringify(Object.keys(lock.skills).sort())) throw new Error('Untracked or missing vendored skill');
  for (const [id, item] of Object.entries(lock.skills)) {
    if (!/^[a-z0-9][a-z0-9_-]*$/.test(id)) throw new Error('Invalid skill id');
    const actual = inventory(path.join(root, '.agents/skills', id));
    const sameFiles = item.files && JSON.stringify(Object.keys(actual.files).sort()) === JSON.stringify(Object.keys(item.files).sort()) && Object.entries(actual.files).every(([p,h]) => item.files[p] === h);
    if (!sameFiles || actual.computedHash !== item.computedHash) throw new Error(`Skill integrity mismatch: ${id}`);
    console.log(`OK ${id}@${item.packageVersion}: ${Object.keys(actual.files).length} files, ${actual.computedHash}`);
  }
}
if (process.argv[1] && fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try { main(); } catch (e) { console.error(`FAIL: ${e.message}`); process.exitCode = 1; }
}
