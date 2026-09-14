#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {fileURLToPath} from 'node:url';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const p = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
const lock = JSON.parse(fs.readFileSync(path.join(root, 'package-lock.json'), 'utf8'));
const assert = (value, message) => { if (!value) throw new Error(message); };
try {
  assert(JSON.stringify(p.build.files) === JSON.stringify(['electron/**','package.json']), 'asar must contain only Electron glue and package metadata');
  assert(p.build.asar === true, 'asar must be enabled');
  assert(p.build.win.target.some(x=>x.target==='nsis') && p.build.linux.target.some(x=>x.target==='AppImage'), 'Windows/Linux release targets missing');
  assert(!p.build.extraResources.some(x=>x.to==='native/bin') && p.build.mac.extraResources.some(x=>x.to==='native/bin'), 'macOS speech helper must only ship on macOS');
  assert(p.build.mac.minimumSystemVersion === '13.0.0', 'Electron 44 requires macOS 13+');
  assert(p.build.beforePack === 'scripts/before-pack.cjs' && p.build.afterPack === 'scripts/after-pack.cjs', 'release validation hooks missing');
  assert(p.build.publish === null, 'packaging must not publish implicitly');
  assert(p.build.artifactName === '${productName}-${version}-${os}-${arch}.${ext}', 'release filenames must identify platform and architecture');
  for (const platform of ['mac', 'linux', 'win']) assert(fs.existsSync(path.join(root, p.build[platform].icon)), `missing ${platform} icon`);
  assert(p.build.nsis.deleteAppDataOnUninstall === false, 'Windows uninstall must preserve user data');
  const toolchain = JSON.parse(fs.readFileSync(path.join(root, 'packaging/toolchain.json'), 'utf8'));
  const hash = filename => crypto.createHash('sha256').update(fs.readFileSync(path.join(root, filename))).digest('hex');
  for (const [filename, expected] of Object.entries(toolchain.inputs)) assert(hash(filename) === expected, `release dependency input changed; regenerate locks: ${filename}`);
  for (const target of ['darwin-arm64', 'linux-x64', 'win32-x64']) assert(hash(`packaging/locks/${target}.txt`) === toolchain.targets[target].lockSha256, `release lock changed: ${target}`);
  for (const target of ['backend/agentdesk','backend/requirements.txt','backend/requirements.lock','frontend/dist','release/clean-seed.zip','release/seed-verification.json']) {
    assert(p.build.extraResources.filter(x=>x.to===target).length === 1, `missing/duplicate release resource: ${target}`);
  }
  for (const entry of p.build.extraResources) assert(!/\.venv|agentdesk\.db|settings\.json|~|\.\.\//.test(entry.from), 'release resources must not copy local environments or live data');
  for (const asset of ['scripts/adpkg.py', 'scripts/package_contract.py', 'scripts/tool_lint.py', 'schemas/skill-package.schema.json', 'schemas/tool-manifest.schema.json', 'schemas/package-preview.schema.json']) {
    const entries = p.build.extraResources.filter(x => x.to === asset);
    assert(entries.length === 1 && entries[0].from === asset && !entries[0].filter, `missing or remapped extension validation asset: ${asset}`);
    assert(fs.existsSync(path.join(root, asset)), `missing extension validation source: ${asset}`);
  }
  assert(/^\d+\.\d+\.\d+$/.test(p.devDependencies.electron), 'Electron must use an exact version');
  assert(lock.packages['node_modules/electron'].version === p.devDependencies.electron, 'Electron lock mismatch');
  assert(lock.packages[''].devDependencies.electron === p.devDependencies.electron, 'root lock mismatch');
  assert(p.engines.node === '>=22.12.0' && lock.packages[''].engines.node === p.engines.node, 'Node engine must match Electron 44 minimum (22.12.0)');
  console.log(`Release configuration passed: Electron ${p.devDependencies.electron}, no backend/frontend duplicate in asar, validated seed required.`);
} catch(e) { console.error(`FAIL: ${e.message}`); process.exitCode=1; }
