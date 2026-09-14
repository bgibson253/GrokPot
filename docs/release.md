# Preparing native releases

GrokPot builds a macOS Apple silicon DMG, Linux x64 AppImage and Windows x64 NSIS
installer. Package on the matching native OS/architecture. The app includes its
own Python and backend dependencies; users do not install Python to launch it.
`npm run dist` and `npm run release:build` prepare a candidate and never upload it.

## Local build

Install the versions in `.nvmrc` and `.python-version`, then prepare developer
dependencies as described in [platform support](platform-support.md).

```sh
npm ci
python -m pip install --require-hashes --only-binary=:all: -r packaging/uv.txt
npm run release:runtime
# macOS only: CMake and Xcode command-line tools are required.
npm run setup:voice
npm run release:build
```

`release:runtime` creates `.release-work/python`. The output must be absent. To
retain an earlier runtime, move it aside before rebuilding, or supply `--output`
and set `AGENTDESK_PYTHON_BUNDLE` to that directory when packaging. An existing
trusted runtime with the documented RUNTIME.json contract remains supported.

The release entry point builds the frontend and native helper, regenerates and
verifies a synthetic clean seed against the current backend schema, checks
component versions, verifies a relocated Python runtime, then packages it. The
seed contains zero projects and only Concierge and Administrator. It never copies
the operator's application database, settings, accounts, agents or credentials.
The source `release-input` pair is refreshed; it is disposable generated input.

Output filenames identify the platform and architecture:

- `release/GrokPot-0.5.0-mac-arm64.dmg`
- `release/GrokPot-0.5.0-linux-x86_64.AppImage`
- `release/GrokPot-0.5.0-win-x64.exe`

The version comes from package.json; use `scripts/version-sync.mjs` when changing
it. The PNG export of the existing mascot is converted to ICNS/ICO by
**electron-builder**, and is used directly on Linux. Windows uses a per-user
installer with a directory chooser and preserves user data on uninstall.

## Runtime provenance and dependency updates

This project reuses [uv](https://github.com/astral-sh/uv), maintained by Astral and
licensed MIT/Apache-2.0, instead of implementing a Python downloader/resolver.
Pinned uv 0.12.13 wheel hashes are in `packaging/uv.txt`. Its embedded download
catalogue supplies [python-build-standalone](https://github.com/astral-sh/python-build-standalone)
CPython 3.11.15. uv verifies the upstream archive checksum. No global Python,
Windows registry entry, shell profile, or PATH installation is created by the
runtime builder. Only the isolated downloaded copy is modified.

`packaging/locks/{darwin-arm64,linux-x64,win32-x64}.txt` contain exact versions and
wheel hashes. They are resolved separately using the previously tested dependency
snapshot as constraints. For example, Windows resolves pywin32 and excludes
uvloop. They include Playwright so browser setup only downloads Chromium into the
user cache and does not modify the signed application. Chromium, provider
credentials, Git, Node for external tools, and local model downloads are not
included in the installer.

To update locks deliberately, install pinned uv, then run this for each target
(`aarch64-apple-darwin`, `x86_64-unknown-linux-gnu`, `x86_64-pc-windows-msvc`):

```sh
uv pip compile backend/pyproject.toml packaging/runtime-tools.in --extra browser --python-version 3.11.15 --python-platform TARGET --generate-hashes --only-binary :all: --constraint backend/requirements.lock --no-config --output-file packaging/locks/PLATFORM-ARCH.txt
```

Review changed versions, hashes and licensing, update `packaging/toolchain.json`
input/lock SHA-256 values, rebuild runtimes on all three hosts, and rerun native
acceptance. The toolchain check rejects stale dependency inputs. It does not claim
byte-for-byte identical installers: signing timestamps and generated seeds vary.

The bundle preserves upstream license files and adds `DEPENDENCIES.json` with
installed package versions/licenses. `RUNTIME.json` records upstream provenance,
platform, architecture and every pre-sign file hash. Internal file aliases are
dereferenced; escaping links and directory aliases are refused. Hashes and
interpreter architecture/imports/pip check are verified before and after copying
into application resources. Verification explicitly disables bytecode writes.
Signing changes native binaries; the signed package's OS signature and final
installer checksum become the integrity check after signing. The pre-sign
inventory is retained as build provenance.

## Signing and notarization

Candidates are deliberately unsigned. Stable public metadata requires signing; an explicitly labeled public beta may use the separate `--prerelease vX.Y.Z-beta.N` mode after all native checks pass.
Use `npm run release:build -- --signed` for distribution builds. This never
publishes either. Credentials are supplied by environment or GitHub secrets;
never put them in source or an archive.

macOS requires `CSC_LINK` (Developer ID certificate) and `CSC_KEY_PASSWORD`, plus
`APPLE_ID`, `APPLE_APP_SPECIFIC_PASSWORD`, and `APPLE_TEAM_ID`. The local command
also accepts electron-builder's Apple API-key or Keychain-profile notarization
configuration. Hardened runtime, Electron JIT permissions, camera and microphone
entitlements are configured. Signed stable macOS acceptance requires a valid deep code
signature, Gatekeeper assessment and a stapled notarization ticket.

Windows requires `WIN_CSC_LINK` and `WIN_CSC_KEY_PASSWORD` for an exportable signing
certificate. The signed stable build requires signing, and smoke verifies the installer
and installed application with Authenticode. Organizations using a hardware key
or cloud signing must configure their supported electron-builder signing backend
before release; this file does not claim one is connected. Linux packages have
SHA-256 checksums and native launch checks.

The asar contains Electron glue and package metadata only. Backend/frontend,
validation schemas, clean seed and runtime appear once in Resources. The Python
and native dependencies are included before signing. No automatic updater is
configured; upgrades use a new installer and preserve existing application data.

## Native acceptance

```sh
npm run release:smoke -- release/GrokPot-0.5.0-mac-arm64.dmg --evidence /absolute/new-smoke-directory
# Distribution acceptance adds --signed.
# Windows NSIS acceptance also adds --allow-installer, on a disposable machine.
# Linux GUI-less CI runs the same command under xvfb-run -a.
```

The portable smoke command mounts a DMG read-only, extracts an AppImage and runs
AppRun, or installs NSIS into a fresh directory. Windows installer tests must run
on a disposable machine because installation also writes per-user registry and
shortcut entries. `--inspect-only` supports an unpacked application or macOS DMG;
it is never publication evidence. `--python` is allowed only for explicitly
external-Python developer artifacts created with the lower-level builder hooks.

Smoke isolates backend data, Electron profile and user caches, selects a free
loopback port, rejects reuse of an occupied backend, checks the real health/schema
contract and version, checks that served HTML equals packaged HTML, waits for the Electron renderer
to mount the application, and cleans up
its own process tree. It retains logs and a JSON result with the exact installer
SHA-256 and byte size. It does not restart the user's running GrokPot.

Before public release, also test GUI use, provider sign-in, camera/microphone,
browser download, Git/CLI discovery, local models, project persistence, upgrades
from a previous installer and uninstall on clean native machines. Automated
startup is necessary evidence, not a claim that those interactions passed.

## GitHub and website handoff

`.github/workflows/release.yml` is manual (`workflow_dispatch`) and pins official
GitHub actions to reviewed commit hashes. It builds on macOS 15 arm64, Ubuntu
22.04 x64 and Windows 2022 x64, runs release regressions and native installer
acceptance, and uploads candidate installers to Actions artifacts. All three
jobs must pass before assembling the publication bundle.

Configure the GitHub secrets `MAC_CSC_LINK`, `MAC_CSC_KEY_PASSWORD`,
`WIN_CSC_LINK`, `WIN_CSC_KEY_PASSWORD`, `APPLE_ID`,
`APPLE_APP_SPECIFIC_PASSWORD`, and `APPLE_TEAM_ID` for signed mode. Restrict who
can run signed workflows and change the release workflow. Unsigned runs receive
no signing credentials. Select **signed** and optionally **create_draft** when
ready. Only the draft job has `contents: write`; the result remains a draft until
published. The workflow does not deploy the website.

`release:metadata` requires all three installers and their `smoke-macos.json`,
`smoke-linux.json`, `smoke-windows.json` results. It refuses changed bytes, missing
native evidence, wrong versions/architectures, external Python and inspection-only
results. `--public` additionally requires macOS/Windows signing acceptance. The mutually exclusive `--prerelease vX.Y.Z-beta.N` mode retains every native integrity/launch gate and labels unsigned macOS/Windows downloads explicitly. It
outputs `SHA256SUMS.txt`, `release-evidence.json` and the website's schema-version-1
`release.json`. Candidate metadata keeps every download disabled.

After native acceptance and a release publication request:

1. Upload/publish the verified installers and checksums on the actual GitHub
   repository. The generated links use that repository and `v<VERSION>` tag.
2. Download the public assets and compare their SHA-256 against the manifest.
3. Copy the verified public `release.json` to the website workspace's
   `public/release.json`, then deploy to the intended Cloudflare Pages project through the supported GrokPot Cloudflare tool.
4. Verify all three links on https://GrokPot.app and download
   each artifact. Keep a platform unavailable if its release is not verified.

Do not deploy metadata pointing to a draft/private/missing GitHub release. A
repository URL and signing credentials must be configured at publication time;
none is guessed or stored by these source changes.

For a clean source handoff without using the unrelated ancestor Git repository:

```sh
npm run release:source -- --output /absolute/new/GrokPot-source.zip
```

The exporter allowlists application source, workflows, packaging, docs and clean
release input; it excludes virtualenvs, node_modules, evidence, built installers,
local databases, environment files and signing keys. Review the source archive
before creating/linking its intended repository. No new license for the user's
source code is granted by this preparation.

## Public unsigned beta

An explicitly requested beta publication can use unsigned native artifacts. After all three native jobs pass, download the publication bundle, verify each installer against its smoke evidence, and run:

```sh
python scripts/release_metadata.py --artifacts artifacts --repository bgibson253/GrokPot --version 0.5.0 --output beta-publication --prerelease v0.5.0-beta.1
```

Publish the matching GitHub tag as a **pre-release**, with prominent unsigned/Gatekeeper/SmartScreen and acceptance limitations. Never label it signed or stable. Attach installers, source, checksums and sanitized evidence. Download the public assets and verify hashes before deploying `release.json` to Cloudflare Pages. Pages hosts the website; GitHub Releases hosts the large binaries. Do not put installers in Pages, whose individual file-size limit is smaller. A later signed stable release must still pass `--public` and OS-signature checks.

GitHub Actions uses Python 3.11.9 to bootstrap the build tooling because the official `actions/python-versions` manifest has no macOS/Windows binaries for 3.11.15. The released application still bundles checksum-verified python-build-standalone 3.11.15 from the pinned uv toolchain.
