# Signed skill and tool packages (`format: 1`)

Status: staged L1 package and local-registry contract. The CLI is
`scripts/adpkg.py`; `schemas/skill-package.schema.json` describes the generated
manifest. This code does not install into, inspect, or modify the live
`~/.agentdesk` directory.

GrokPot runtime loading of signed registry packages is unsupported and not
certified in this candidate. The Backend rescan/materializer does not consume
this registry, and package-specific permission enforcement is unavailable.
CLI install/update/rollback changes only the explicitly selected standalone
registry; an active registry pointer does not activate a GrokPot skill/tool
or establish runtime trust.

## Source metadata

A package directory contains exactly one root `SKILL.md` or `TOOL.md`. Its YAML
front matter keeps the existing `name` field and adds this exact block:

```yaml
package:
  format: 1
  id: example.my-skill
  version: 1.2.3
  publisher: Example Publisher
  requires:
    python: ">=3.10"
    node: ">=20"
    os: [darwin]
    bins: [git]
    tools: [web_search]
    mcp: []
  permissions:
    network: [api.example.com]
    fs: [workspace]
    env: []
    secrets: []
    approval: first
```

`format`, `id`, `version`, `publisher`, `requires`, and `permissions` are the
only accepted `package` keys. `version` is strict SemVer. `name` becomes the
package slug, while the descriptor filename selects `kind: skill` or
`kind: tool`.

For an unchanged vendored directory that has a root descriptor but no
GrokPot `package` block, `pack --metadata JSON` supplies that same six-key
package object explicitly. The JSON must be an object with exactly `format`,
`id`, `version`, `publisher`, `requires`, and `permissions`; `kind` and `slug`
still come from the descriptor filename and its existing `name`. The descriptor
and every other payload byte are packaged unchanged. Command-line metadata
overrides a front-matter package block when both are present.

All six requirement fields are emitted in canonical manifests. Empty Python or
Node strings mean no version constraint; an empty OS list means any OS. During
install, update, and rollback, the CLI checks Python, Node, OS, and executable
requirements. Required GrokPot tools and MCP servers must be named explicitly
with repeatable `--available-tool` and `--available-mcp` options because the CLI
does not read live GrokPot configuration.

Permissions are declarations, not capabilities granted by this CLI. They use
the shared object shape from `schemas/tool-manifest.schema.json`: `network` is
`none` or a non-empty domain list; `fs` contains `workspace` and/or absolute
read-only `ro:/...` paths; `env` and `secrets` are named allowlists; `approval`
is `always`, `first`, or `never`. Installation does **not** enforce these
permissions. Packaging and verification call the parent-owned
`scripts/tool_lint.py:permission_errors()` validator so package declarations
use exactly the same schema and normalized path/host checks as tool lint.

Packaging and every package inspection also call the parent-owned offline
`scripts/package_contract.py:validate_payload()` hook. That hook validates the
complete generated manifest against this package schema, requires the payload's
root descriptor to match `package.kind` and `package.slug`, and, for `TOOL.md`,
requires a supported runtime kind plus exact agreement between the descriptor
and signed-package permissions. The hook runs before package creation and after
signature verification during verify/install/update/rollback; it is validation
only and does not grant or enforce permissions.

## ZIP and manifest format

The `.adpkg` extension is a ZIP file. Every entry is a regular file with a
UTF-8/NFC, relative POSIX path. Backslashes, absolute paths, `.`/`..` segments,
directory entries, symlinks, devices, encryption, duplicate names, and reserved
root payload names `MANIFEST.json` and `MANIFEST.sig` are rejected. Verification
also rejects a ZIP entry not declared in the manifest or a declared entry not
present in the ZIP. Per-file and total expanded-size limits are applied before
extraction.

`MANIFEST.json` contains exactly:

```json
{
  "format": 1,
  "package": {
    "id": "example.my-skill",
    "version": "1.2.3",
    "kind": "skill",
    "slug": "my-skill",
    "publisher": "Example Publisher",
    "requires": {},
    "permissions": {}
  },
  "files": [
    {"path": "SKILL.md", "sha256": "<lowercase hex>", "size": 123}
  ]
}
```

The example abbreviates the two nested objects; generated manifests contain all
required keys. `files` is sorted by path. Its SHA-256 is over the exact payload
bytes. The manifest never lists itself or the signature.

### Canonical bytes and signing

Canonical JSON is UTF-8 JSON with object keys sorted lexicographically, no
insignificant whitespace (`separators=(",", ":")`), Unicode emitted directly
(`ensure_ascii=false`), non-finite numbers forbidden, and exactly one trailing
LF byte. Duplicate JSON keys are invalid. The exact canonical bytes stored as
`MANIFEST.json` are the complete Ed25519 message; there is no pre-hash,
domain-prefix, or alternate serialization.

`MANIFEST.sig` is also canonical JSON with exactly these fields:

```json
{"algorithm":"Ed25519","key_id":"sha256:<64 lowercase hex>","signature":"<standard padded base64>"}
```

The decoded signature is exactly 64 bytes. `key_id` is SHA-256 of the raw
32-byte Ed25519 public key, prefixed by `sha256:`. Signing keys are unencrypted
PKCS#8 PEM Ed25519 private keys. Trust files are Ed25519 SubjectPublicKeyInfo PEM
or exactly 32 raw public-key bytes.

The package does not contain a trusted public key. A matching key must come from
an explicit `--trust FILE_OR_DIRECTORY`, or—only for registry commands—from the
trust path derived from the explicitly supplied root:
`ROOT/trust/keys`. A key embedded as an extra ZIP file is rejected as
unmanifested and could not establish trust in any case.

### Minisign assessment

Format 1 is **not minisign-file compatible**. Minisign has its own public-key
and signature framing, key-ID convention, trusted-comment/global-signature
layer, and protocol serialization. The existing Python `cryptography`
dependency provides standards-based Ed25519 signing but not that minisign
protocol, and no existing dependency supplies it. Treating a raw Ed25519
signature as a minisign signature would be misleading. A later format can add
an explicitly versioned minisign algorithm after its framing and signed-byte
contract are implemented and tested.

## CLI

For the short lint/pack/inspect/sign/verify workflow and consumer preview contract,
see [Prepare an extension](extension-upload.md). The new lint/inspect commands are
read-only and `pack --metadata-file FILE` accepts the same metadata as `--metadata`.


Use the GrokPot backend interpreter, which already carries the staged Python
dependency set:

```bash
PY=backend/.venv/bin/python

# Deterministic unsigned package, then detached signing in place.
$PY scripts/adpkg.py pack path/to/skill -o /tmp/my-skill.adpkg
$PY scripts/adpkg.py sign /tmp/my-skill.adpkg --key /secure/publisher-private.pem

# Or sign during packing.
$PY scripts/adpkg.py pack path/to/skill -o /tmp/my-skill.adpkg \
  --key /secure/publisher-private.pem

# Preserve an unchanged vendor payload that lacks a package block.
$PY scripts/adpkg.py pack path/to/vendor-skill -o /tmp/vendor.adpkg \
  --metadata '{"format":1,"id":"vendor.skill","version":"2.2.0","publisher":"Vendor","requires":{"python":"","node":"","os":["darwin","linux"],"bins":["vendor"],"tools":[],"mcp":[]},"permissions":{"network":"none","fs":["workspace"],"env":[],"secrets":[],"approval":"always"}}' \
  --key /secure/publisher-private.pem

# Standalone verification never selects trust implicitly.
$PY scripts/adpkg.py verify /tmp/my-skill.adpkg \
  --trust /secure/publisher-public.pem --check-requirements
```

`pack` refuses an existing output, source symlinks/non-regular files, a reserved
manifest name, and output inside the source. `sign` accepts only an unsigned
package and replaces it atomically when no `-o` is supplied. ZIP timestamps,
entry modes, order, and compression settings are deterministic; Ed25519
signatures are deterministic as well.

Registry commands always require `--root`; there is no default:

```bash
ROOT=/tmp/agentdesk-disposable-registry
mkdir -p "$ROOT/trust/keys"
cp /secure/publisher-public.pem "$ROOT/trust/keys/publisher.pem"

$PY scripts/adpkg.py install /tmp/my-skill-v1.adpkg --root "$ROOT" \
  --source https://registry.example/my-skill/1.0.0
$PY scripts/adpkg.py update /tmp/my-skill-v2.adpkg --root "$ROOT" \
  --source https://registry.example/my-skill/2.0.0
$PY scripts/adpkg.py rollback example.my-skill --root "$ROOT"
$PY scripts/adpkg.py list --root "$ROOT"
```

An explicit `--trust` on install/update/rollback overrides the registry trust
directory. The CLI resolves and refuses the actual live `~/.agentdesk` data root,
an `AGENTDESK_DATA_DIR` root, their descendants, and symlink-equivalent paths.
Managed registry and implicit trust paths must remain beneath that resolved
root and cannot be symlinks. No registry command works without an explicit
root argument.

`install` is for a new package ID. `update` requires an installed package and a
strictly newer SemVer precedence; it rejects any version whose immutable release
already exists. `rollback` re-verifies the stored target package, signer,
requirements, recorded hashes/metadata, exact release layout, and extracted
payload bytes before changing state.

## Registry layout and transactions

For an explicit `ROOT`, the CLI owns:

```text
ROOT/
  trust/keys/                         # populated explicitly, never by a package
  registry/
    .lock
    index.json                        # all immutable releases + active/history
    skills-lock.json                  # generated active-version lock
    active/<package-id>.json          # atomic active pointer
    packages/<package-id>/<version>/
      package.adpkg                   # exact verified archive bytes
      release.json                    # version/signer/source/permissions metadata
      payload/...                     # verified files, regular mode 0644
```

Release directories are immutable and version replacement is refused. Each
mutation verifies signature, content, metadata, and requirements before it
acquires the registry lock or constructs its next state. It stages a release,
index, active pointer, and generated lock on the same filesystem, then activates
each with `os.replace`. If an activation step raises, the transaction removes
new destinations and restores byte-for-byte backups before returning failure.
If restoration also fails, the CLI retains `.txn-*` with `recovery.json` and
the remaining backups. Later mutations refuse to proceed until the registry is
repaired; do not delete these recovery files. Process termination or power loss
can also leave such a transaction. Automatic crash recovery is not implemented.
The registry commit spans multiple files. Readers, including Backend consumers,
must acquire `registry/.lock` while reading the index and active pointer; the
CLI `list` does this. A pending `.txn-*` blocks reads through `list` and all
mutations until repair. Registry hashes cover both the canonical manifest and
exact signed ZIP.

The generated lock records active `id`, `version`, manifest/package SHA-256,
signer key ID, and source. `list` reports active version, rollback history, and
all retained immutable versions.

## Integration hooks and current limits

- Offline validation is integrated: `adpkg.py` calls `permission_errors()` and
  `package_contract.validate_payload()` to validate the complete manifest, root
  descriptor identity, and TOOL.md/package permission agreement. These checks
  do not register tools or enforce execution permissions.
- Backend's signed-registry rescan/materializer is unavailable and not certified.
  Ordinary skill and custom-tool folder scans do not consume this registry.
  A future consumer must verify explicit signer trust, signature, archive,
  manifest and payload hashes, requirements, descriptor identity and permissions;
  acquire the registry lock; refuse pending transactions; and resolve verified
  immutable payloads. Reading `active/*.json` alone is insufficient. This package
  supplies no replacement runtime hook or activation command.
- Permission declarations do not alter Backend's existing authorization or
  approval behavior. Network, filesystem, environment and secret isolation need
  Backend implementation and denial-path verification before runtime support
  can be claimed.
- The standalone CLI is wired as `npm run skill -- ...`. Packaging and dependency
  preparation do not establish Backend integration or runtime certification.
- Registry locking currently uses `fcntl`, matching GrokPot's supported macOS
  target. A Windows port needs an equivalent inter-process lock before registry
  mutation is enabled there.
- Format 1 supports one signer per package and no revocation/timestamp service,
  transparency log, remote registry transport, or online update discovery.
