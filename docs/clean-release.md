# Clean-release contract

A public release is built for a new user. It must not be a copy of the publisher's application profile.

## Included defaults

The synthetic seed is generated from the current schema and canonical prompts. It contains exactly Concierge and Administrator, no projects, and zero rows in every other application table. SQLite integrity, schema, agent fields and absence of old free-page/sequence data are verified by `agentdesk.release_seed`.

Normal first-run startup creates the built-in skill catalogue and disabled custom-tool examples. Concierge receives Writing style; Administrator receives Project brief, Web research, Writing style and Code review. Deploy to Vercel is available in the catalogue for relevant work. Role-specific built-in tools are available under default approvals. No account connection is implied by assigning an instruction pack or enabling a tool.

Every skill starts with `use_count = 0` and no last-use timestamp. Token/cost usage and tool-use rows are empty. No memories, transcripts, tasks, workflows, schedules, approvals, account grants or project files are copied from the publisher.

## Excluded material

- Live `~/.agentdesk` contents and Electron/browser profiles.
- Vault passwords, encrypted vault files, wallet/email/social data and provider credentials.
- GitHub/Vercel/Cloudflare tokens, account identifiers, linked deployments and individual permission grants.
- User-created agents, the AgentDesk development project, memories and personal instructions.
- Usage counters, logs, screenshots of personal state, development evidence and previous Git history.
- Operator-installed development skills, local model files, environment files, signing keys, virtualenvs and node_modules from the source export.

The packaging allowlist bundles application code, the built frontend, native resources, a verified standalone Python runtime and the generated seed. Runtime licensing files and a dependency inventory are retained. Source publication begins in its own Git root and does not use any ancestor repository.

## Repeatable verification

```bash
npm run release:seed
npm run release:check
# In the prepared Python environment:
python -m pytest -q backend/tests/test_release_seed.py backend/tests/test_fresh_install.py
npm run release:source -- --output /absolute/new/GrokPot-source.zip
```

Run the native installer smoke on each operating system and compare the final public download's SHA-256 with its smoke evidence. Scan the exported source for credentials and personally identifying paths before uploading it. Pattern scanning supplements the allowlist and semantic seed verification; it is not a guarantee that arbitrary secrets can always be recognized.

An existing installation keeps its own data. This release process does not reset the publisher's active application, clear live usage, disconnect accounts or change live permissions. A new user receives an empty profile because none of that data is distributed.

The Windows x64 runtime omits four unused ARM64 pip/setuptools launcher templates before its file inventory is generated. Native x64 launchers, Python dependencies and licensing files are retained, and the installed runtime must still match its complete inventory. The exclusions are recorded in runtime provenance.
