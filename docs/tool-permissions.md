# Tool permission declarations

Status: static package and descriptor validation only. GrokPot's prepared
backend does not parse/persist these five permission fields or enforce their
package-specific restrictions. Runtime permission enforcement is unsupported and
not certified. Existing runtime authorization and approval behavior remains in
force; declarations cannot grant access or weaken it. In particular,
`approval: never` does not bypass an existing approval gate.

Prepared tool descriptors declare all five fields in
`schemas/tool-manifest.schema.json`: `network`, `fs`, `env`, `secrets`, `approval`.
Use `network: none` or explicit hostnames (`*.example.com` permits subdomains),
`fs: [workspace]` or normalized absolute `ro:/path` mounts, uppercase environment
names and setting names ending in `_api_key`. References retain the runtime's
`$ENV:NAME` / `$SETTING:name_api_key` syntax.

Run `npm run tool:lint` for bundled documentation and examples. New examples run
with `--strict`; legacy declarations print warnings and never silently acquire
permissions. URL/secret checks inspect configuration fields, not prose examples.
Diagnostics locate configuration entries by position without printing their keys
or values, either of which may contain credentials. Lint is static: shell code,
redirects and generated URLs require Backend's runtime enforcement. This schema
does not itself enforce sandbox access or enable any tool.

Backend owns the unavailable permission parser and enforcement hooks, including
host validation before/after redirects, mounts, environment and secret allowlists,
and their interaction with existing approvals. Static lint cannot certify any of
these execution restrictions. Frontend owns permission
display. Keep package `permissions` consistent with the TOOL.md permissions object.

## Approval and replay safety

The prepared Backend adds `toolkit.register(..., replay_safe=False)`. The default
is false: recovery must not rerun an uncertain in-flight tool call unless its
registration explicitly opts in with `replay_safe=True`. `safe=True` controls
approval classification; it does not imply replay safety or enable automatic
retry. Existing handler signatures and approval behavior remain unchanged.
These are registry arguments, not new `TOOL.md` or `SKILL.md` permission fields.

Completed checkpoint results are reused. Leave replay safety false unless
retrying an interrupted or uncertain call has been shown not to duplicate
external effects. Interrupted native turns stop for inspection because their
autonomous effects cannot be reconstructed safely.

Recorded offline replay uses saved provider replies and tool outputs without
calling tools, providers or the network, or modifying the task. It reproduces
recorded decisions; it does not generate a new response to an edited prompt
or establish that a tool can safely execute again.
