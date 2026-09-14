# Install GrokPot

Start at [GrokPot.app](https://GrokPot.app) or the [official GitHub releases](https://github.com/bgibson253/GrokPot/releases). Download the asset for your operating system and architecture, plus `SHA256SUMS.txt`. Files from Actions are build candidates until explicitly published as a release.

## Verify your download

Compare the checksum of the file with its entry in `SHA256SUMS.txt`:

```bash
# macOS
shasum -a 256 GrokPot-0.5.0-mac-arm64.dmg
# Linux
sha256sum GrokPot-0.5.0-linux-x86_64.AppImage
```

```powershell
# Windows PowerShell
Get-FileHash .\GrokPot-0.5.0-win-x64.exe -Algorithm SHA256
```

Checksums detect changed downloads. An unsigned beta does not provide verified publisher identity. macOS Gatekeeper or Windows SmartScreen may warn or block it. Only proceed through the operating system's normal, per-application review if you trust the downloaded release and its source. Do not disable system-wide protection. A source installation is another option. Beta native startup checks do not establish that every provider, microphone, browser or upgrade path works on every machine.

## macOS

Requirements: macOS 13+, Apple silicon. Download the `mac-arm64.dmg`, open it, and drag **GrokPot** into **Applications**. Eject the image and launch GrokPot from Applications.

Native voice features use the microphone permission you grant. Camera access is optional. Install Git if you want repository operations. External Node-based tools and provider CLIs may need their own installation. Python is included in the installer.

## Linux

Use a graphical x86-64 Linux desktop. The release build targets Ubuntu 22.04; native startup is exercised in that environment. Other distributions need compatible Electron/GTK/NSS/audio/GBM libraries and should be tested independently.

```bash
chmod +x GrokPot-0.5.0-linux-x86_64.AppImage
./GrokPot-0.5.0-linux-x86_64.AppImage
```

If the host lacks FUSE support, use AppImage's normal extraction mode:

```bash
./GrokPot-0.5.0-linux-x86_64.AppImage --appimage-extract
./squashfs-root/AppRun
```

Keep the extracted directory together. Run as an ordinary desktop user. Python is bundled; Git, external tool runtimes and local-model services are optional separate dependencies. The macOS speech helper and iMessage are unavailable here.

## Windows

Use x64 Windows with support for the bundled Electron version. Download `win-x64.exe`, run the per-user installer and choose the installation directory. Launch **GrokPot** from the Start menu or shortcut. Administrator installation is not required. The installer preserves application data on uninstall.

Python is bundled. Install Git for repository tools and Node when external tools need it. The macOS native speech helper and iMessage are unavailable. Windows command-line provider sign-in and optional features depend on the installed provider software.

## Configure your own account

The first screen has Concierge and Administrator, no projects and no previous usage. In **Settings → Models**, connect an API provider, a supported subscription integration, or a local endpoint. Choose the default model. Subscription access is subject to the provider's plan and usage limits; API calls can be metered.

GitHub, Vercel and Cloudflare start disconnected. Connect each only when you want it. Create your own email/social/wallet vault password in the relevant Settings section. No vault or account credentials come from the publisher. The default approval mode is `risky`; inspect the displayed approval settings before granting access.

Ask Concierge to create a project. New work creates its own plans, agents, files and usage history. Installation does not create an AgentDesk/GrokPot development project.

## Run from source

Prerequisites: Git, Node 22.12+ with npm, and Python 3.11. `.nvmrc` and `.python-version` give the pinned build versions. Source setup does not install system software. Network access is needed to fetch dependencies. On macOS, the native speech build also needs Xcode command-line tools.

```bash
git clone https://github.com/bgibson253/GrokPot.git
cd GrokPot
# macOS / Linux
bash setup-mac.sh
npm start
```

On Windows, use PowerShell:

```powershell
git clone https://github.com/bgibson253/GrokPot.git
cd GrokPot
py -3.11 -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
.\backend\.venv\Scripts\python.exe -m pip check
npm ci
npm run build
npm start
```

Virtualenv activation is unnecessary: the launcher locates the platform's interpreter under `backend/.venv`. Use `AGENTDESK_PYTHON` for an explicit interpreter if needed. `npm run dev` runs the development backend, Vite and Electron. The default backend binds to `127.0.0.1:8765`; stop an existing GrokPot instance normally before launching another on that port.

## Updates and troubleshooting

Back up from Settings before upgrading. Quit GrokPot normally, then install the new release. Existing local data stays in place. Never delete your data directory to fix an installer issue without a separate backup and an intentional reset decision.

For source dependencies, `npm run doctor -- --environment-only` checks the local environment. Provider connection checks happen in Settings. If startup reports a missing dependency, preserve the diagnostic and correct the named dependency. Check [platform support](platform-support.md) for feature limits and [GitHub issues](https://github.com/bgibson253/GrokPot/issues) for reports.
