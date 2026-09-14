# Platform support and release boundaries

| Target | Package | Release runner | Current native verification |
|---|---|---|---|
| macOS 13+ Apple silicon | DMG arm64 | macOS 15 arm64 | See latest release evidence |
| Linux x64 | AppImage | Ubuntu 22.04 x64 | Requires native workflow and clean-machine acceptance |
| Windows x64 | NSIS per-user installer | Windows 2022 x64 | Requires native workflow and clean-machine acceptance |

The frontend and Python backend have portable launch/resource paths. Release
runtimes are bundled with exact, separately resolved dependency locks. Native
execution is required before packaging; cross-compilation is intentionally
refused. Intel macOS and Linux/Windows arm64 are not part of this release matrix.
Do not advertise additional architectures without adding their locks/runners and
passing native acceptance. Native speech and iMessage are macOS-only.

## Development

Use Node and Python versions from `.nvmrc` and `.python-version`. macOS/Linux can
use `npm run setup`. Windows PowerShell setup is:

```powershell
python -m venv backend/.venv
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
npm ci
npm run build
npm start
```

Use `AGENTDESK_PYTHON` for an explicit interpreter path. Windows resolves
`backend/.venv/Scripts/python.exe`; macOS/Linux resolve `backend/.venv/bin/python`.
Build/setup do not start or restart the application. The legacy aggregate
`npm run check`, setup/update wrappers and POSIX-only tooling fixtures still
require Bash; the release workflow uses individual portable checks instead.

## Runtime and system requirements

Installers contain Python, the Python dependencies, Playwright's driver and the
application. Browser Chromium is downloaded on request to the user cache.
Provider subscriptions/API credentials, provider CLI requirements, Git, external
Node-based tools and local model files remain user setup. Linux needs a supported
graphical session and Electron system libraries; CI uses Xvfb and tests AppImage
extraction without depending on FUSE. Test the actual desktop distributions
before claiming their support. Windows command shims, cancellation of descendant
processes and provider sign-in require clean-machine acceptance.

See [release preparation](release.md) for exact commands, runtime provenance,
signing, native smoke, GitHub drafts, website metadata and publication handoff.
Website download links require actual public artifacts that pass native startup acceptance.
Unsigned public betas must be labeled as such; stable distribution requires signing. A successful local build is not evidence of Linux/Windows launch,
Apple notarization or Windows publisher signing.
