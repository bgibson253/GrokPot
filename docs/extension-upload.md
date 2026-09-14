# Prepare a skill or tool for upload

Use the existing format-1 packager with the GrokPot backend Python environment.
No installation or additional dependency is needed. Run these commands from the
source root after this candidate is integrated. They only read the selected
directory and write the selected output archive; lint/inspect write nothing.

For the included TOOL.md example:

```sh
PY=backend/.venv/bin/python
$PY scripts/adpkg.py lint examples/tools/offline-summary --metadata-file examples/packages/offline-summary.metadata.json
$PY scripts/adpkg.py pack examples/tools/offline-summary --metadata-file examples/packages/offline-summary.metadata.json -o /tmp/offline-summary.adpkg
$PY scripts/adpkg.py inspect /tmp/offline-summary.adpkg
```

Change the example publisher, ID and requirements to your own before distribution.
The sidecar is kept outside the payload so vendor files remain byte-for-byte
unchanged. A package already containing the six-key `package` front-matter block
needs neither metadata option. For unsigned legacy SKILL.md/TOOL.md imports, use
the Backend-supported import flow; do not describe an ordinary ZIP as signed.

If you already have an Ed25519 PKCS#8 PEM publisher key and independently obtained
trusted public key, packing and signing can happen in one command:

```sh
$PY scripts/adpkg.py pack path/to/extension -o /tmp/extension.adpkg --key /secure/publisher-private.pem
$PY scripts/adpkg.py inspect /tmp/extension.adpkg --trust /secure/publisher-public.pem
$PY scripts/adpkg.py verify /tmp/extension.adpkg --trust /secure/publisher-public.pem --check-requirements
```

Alternatively sign an existing unsigned archive:
`$PY scripts/adpkg.py sign /tmp/extension.adpkg --key /secure/publisher-private.pem`.
Use a fresh output filename: pack refuses to overwrite. Keep private keys outside
the source directory; every regular payload file is included. Keys are not
generated, downloaded, uploaded or selected implicitly by this workflow.

## Before and after

Previously, authors used `tool-lint.py TOOL.md --strict` for tool declarations,
then `adpkg.py pack ... --metadata '<long JSON>'`, optionally `sign`, and
`verify --trust`. There was no public read-only package preview or source-package
lint command. Tool lint remains useful for legacy standalone TOOL.md files.

Now `adpkg.py lint DIR` validates exactly the package metadata, payload and tool
permissions used by pack. `--metadata-file FILE` avoids shell-quoted JSON.
`pack --key` still combines packaging and signing; `inspect` gives the manifest,
requirements and declarations without extraction. Lint is optional: pack performs
the same validation itself. No additional format or registry has been introduced.

## Shared format and consumer contract

The archive and canonical signing bytes remain defined by
[skill-packages.md](skill-packages.md) and
[skill-package.schema.json](../schemas/skill-package.schema.json).
The existing [tool schema](../schemas/tool-manifest.schema.json) owns permission
declarations; `package_contract.validate_payload` validates the manifest and
matching root descriptor offline. Do not fork these definitions in UI code.

The new [preview schema](../schemas/package-preview.schema.json) describes JSON
stdout from lint/inspect, not a Backend HTTP response:

| Field | Meaning |
| --- | --- |
| preview_format | 1; version of this CLI response only |
| manifest | Existing format-1 manifest including sorted file hashes/sizes |
| manifest_sha256 | SHA-256 of exact canonical manifest bytes |
| package_sha256 | Exact ZIP hash; null for directory lint |
| signature_status | source, unsigned, or verified |
| signer | null for source/unsigned; trusted public-key fingerprint for verified |
| permissions_enforced | false; declarations are not capabilities |
| runtime_activation | unsupported; offline validation does not activate anything |

Signed input without a trusted key fails with exit 1, no preview on stdout.
An explicit `--trust` requires a signed input, so unsigned content cannot silently
pass as trusted. There is no permissive signature bypass. Lint/inspect do not
check installed tools, binaries, Python, Node or MCP availability; use
`verify --check-requirements` with explicit `--available-tool` and
`--available-mcp` declarations. Those checks still do not prove runtime enforcement.

CLI success is exit 0 and one JSON object; validation/I/O failure is exit 1 and
`[error]` on stderr; argparse usage errors are exit 2. Existing commands retain
their response shapes. Metadata options are mutually exclusive; sidecar JSON
rejects duplicate keys and files over the manifest size limit.

Backend owns upload limits, authorization, trust selection, preview/commit binding,
materialization, rollback of installed content and runtime enforcement. It should
validate the same bytes it commits, reject unsafe archives before writes, and
publish supported formats explicitly. Frontend consumes that API and renders
untrusted metadata as text; it must not spawn the CLI or infer runtime activation
from a successful preview. Require a positive Backend capability before offering
signed-format activation. Until then these files are offline author artifacts,
not a supported runtime installation route.

## Compatibility, migration and rollback

This is additive: existing format-1 archives, keys, manifests, vendor payloads,
legacy metadata strings and pack/sign/verify/registry commands retain semantics.
No data migration is needed. Keep the source-baseline files and apply the reverse
patch only after checking candidate hashes; remove newly added docs/example/test/
preview schema. Archives produced by this version remain readable by the baseline
CLI. Do not reverse over unrelated edits.

The existing 64 MiB/file, 256 MiB expanded/archive and 10,000-file limits are CLI
ceilings, not an instruction for an HTTP service to accept those sizes. The CLI
buffers payloads in memory and is not hardened as a multi-tenant service. Package
content can contain malicious instructions or executable scripts despite a valid
signature. No package payload is executed by lint, inspect, pack or verify.

## Unified import availability after Backend acceptance

The prepared HTTP API embeds this schema as `package_preview`; the surrounding
HTTP envelope remains `contract_version:1` and is not the CLI preview schema.
A valid compatible signed package returns `can_import:false`,
`signature_verified:true`, and `unsupported_permissions`, with no preview token,
extraction, record or activation. This applies even to empty permission grants.
The nested preview retains the complete canonical manifest, archive/manifest
hashes, trusted signer, all five permission declarations, `permissions_enforced:false`
and `runtime_activation:"unsupported"`. Never infer installability from HTTP 200
or a verified signature. No signed Install action is supported.

Only administrator-managed package trust is accepted by the HTTP API; uploads
cannot supply keys or trust paths. Missing verifier or preview assets return
`validator_unavailable`; invalid trust/signatures return `invalid_signature_or_trust`.
Incompatible Python/OS or unverified Node/bin/tool/MCP requirements return
`incompatible_runtime`; import never runs interpreter probes. The offline CLI's
explicit trust and requirement options remain separate author operations.

Signed materialization is unavailable/not certified because execution lacks a
package-bound installation/activation identity. Each enforcement surface also
remains unavailable/not certified:

| Declaration | Missing runtime enforcement |
| --- | --- |
| network | Package-bound outbound allowlists at every boundary, including redirects and resolved hosts. |
| fs | Package-bound workspace/read-only mount policy across execution and filesystem paths. |
| env | Package-bound environment construction and allowlists at each execution boundary. |
| secrets | Package-bound secret resolution and injection allowlists. |
| approval | Package identity/version-bound always/first/never decisions across dispatch; never grants no bypass. |

The separate unsigned passive SKILL.md/folder/ZIP and HTTP TOOL.md flow supports
reviewed, create-only, disabled assigned imports. Tool execution retains existing
approval; skill installation review does not establish per-call enforcement.
Script tools, arbitrary hooks and unsupported credential/capability declarations
are rejected. The HTTP limits are 3 MiB request body, 2 MiB compressed/expanded
content and 128 files, stricter than the offline CLI. Preview/commit uses exact
normalized reviewed bytes and a short-lived destination-bound token.

Backend acceptance covers bounded single-process recovery and injected I/O
failures. It does not certify sudden-power-loss fsync durability, hostile same-user
filesystem mutation or multiple processes sharing an install root. Pre-publication
crashes can leave staging residue for administrator inspection; unknown recovery
state remains quarantined. Legacy immediate-import/editor routes retain existing
semantics. Installed runtime acceptance and source integration remain pending.
