# GrokPot

**A desktop workspace for getting real work done with AI agents.**

[Website — GrokPot.app](https://GrokPot.app) · [Downloads](https://github.com/bgibson253/GrokPot/releases) · [Installation](docs/install.md) · [Feature comparison](docs/comparison.md) · [Report an issue](https://github.com/bgibson253/GrokPot/issues)

Talk to **Concierge**. **Administrator** turns the request into projects, plans and tasks, and creates an implementation agent when work needs one. Follow progress, inspect tools and results, choose models, and approve consequential actions in one desktop application.

```text
You → Concierge → Administrator
                    └── Your projects
                          └── Agents, tasks, files and workflows
```

A new installation starts with **exactly two agents, Concierge and Administrator, and no projects**. There is no preconfigured vault password, account connection, personal permission grant, conversation, memory, token history, or tool/skill usage history. You connect your own services and create your own vault passwords. Built-in capabilities remain available; your personal data is never part of the release.

## Install

Current release: [GrokPot 0.5.0 beta.1 — installers, source and checksums](https://github.com/bgibson253/GrokPot/releases/tag/v0.5.0-beta.1).

Use the [GitHub releases page](https://github.com/bgibson253/GrokPot/releases) for published assets and their SHA-256 checksums. Releases marked **pre-release / unsigned beta** have native startup checks but do not have a verified publisher signature or full clean-machine feature acceptance. Read the release notes before downloading.

| Platform | Native package | Architecture |
| --- | --- | --- |
| macOS 13 or later | `.dmg` — drag GrokPot to Applications | Apple silicon / arm64 |
| Linux desktop | `.AppImage` — make executable, then run | x86-64 / x64 |
| Windows | `.exe` — per-user setup wizard | x86-64 / x64 |

Only assets actually attached to a release are available downloads. Intel Macs and Linux/Windows ARM devices are outside this installer matrix. [Installation, source setup, first-run configuration and troubleshooting](docs/install.md) cover all three platforms.

## What GrokPot brings together

- **An organized project workspace.** Expandable project/agent tree, versioned plans, editable `PROJECT.md`, task dependencies, schedules, agent console, final-results view and visible running/waiting/idle states. Start with one capable implementation agent; add others for independent work.
- **Model choice per agent.** API providers, custom compatible endpoints, local models, and supported ChatGPT/Claude subscription integrations. Choose model tiers and reasoning effort, keep several provider accounts, and inspect usage by project, agent and model. Availability and quotas depend on the provider and your account.
- **Visible automation.** Draw or plan workflows with gates, branches and joins; run them on demand or on an approved schedule. Pause projects or agents, cancel tasks, retry failures and inspect output.
- **Memory and reusable skills.** Global, project and agent memory; reviewable skill proposals; skill import, preview, validation and explicit assignment. Track retained tool calls and skill loads, inspect when they were used, and decide what to remove.
- **A tools workbench.** Built-in tools, custom HTTP/script tools, MCP servers, and per-agent switches. Browse GitHub and mcp.so import sources, review packages before enabling them, and control capability access.
- **Code through deployment.** Workspace files and shell, Git branches and commits, GitHub issues and pull requests, Vercel previews/production/logs/environment variables/domains, and Cloudflare Pages deployment and custom domains. These integrations start disconnected and require your own accounts.
- **Work across the web.** Search, page fetching, browser navigation/forms/screenshots and image inspection. Credentials can be filled through an unlocked email vault; an attached wallet can fill authorized checkouts without exposing card data to the model. Human-only checkpoints still require you.
- **Connected communication.** Telegram, Discord, Slack, SMS and macOS iMessage integrations; connected social providers and approval-gated publishing where supported. Configure only the channels and accounts you want.
- **Voice and local models.** Camera and microphone controls, speech features on supported platforms, and local model backends. The bundled native speech helper and built-in llama.cpp download path are macOS-specific; Ollama/LM Studio or compatible local endpoints provide alternatives on other systems.
- **Operational control.** Approvals, project/global spending budgets, native notifications, searchable history, daily digests, export/backup and project checkpoints with rollback previews. No application-imposed task-step or tool-call-count ceiling; provider quotas, configured budgets and individual tool/request timeouts still apply.
- **Import existing work.** Import supported projects, skills, agents, memories and sessions from Claude Code, Codex, OpenClaw and Hermes. A Grok Bot team can be recreated from a description; this is not access to its private cloud state.

## GrokPot, OpenClaw, Hermes and Grok Bot

GrokPot emphasizes an integrated desktop project workspace: a Concierge/Administrator handoff, visible agent ownership, plans and workflow editing, per-agent model/effort controls, extension usage and cleanup, and built-in GitHub/Vercel/Cloudflare delivery tools.

OpenClaw also has multiple agents, skills, local/custom models, automation and desktop/control interfaces. Hermes also has memory, skills, delegation, tools and desktop capabilities. Grok Bot also has collaborating persistent agents, skills, approvals and computer use. These are not exclusive GrokPot features. The [detailed comparison](docs/comparison.md) explains the workflow differences, additional GrokPot controls, overlap and tradeoffs with links to each product's official documentation.

## First run

1. Open **Settings → Models** and connect a provider you own, or configure a local endpoint.
2. Pick a default model; adjust the frontier/standard/fast/local tier mapping if desired.
3. Keep or customize the default approval settings. GitHub, Vercel, Cloudflare, messaging and social connections are optional and begin empty.
4. Create a vault password only when you need email accounts, connected social accounts or wallet features. No publisher password is supplied.
5. Ask Concierge for a project, or use **New project**. Projects and further agents are created for your work.

Concierge receives the built-in **Writing style** skill. Administrator receives **Project brief**, **Web research**, **Writing style** and **Code review**. Their role-specific tools are enabled, with ordinary approval rules; starter custom tools remain disabled. The **Deploy to Vercel** starter skill is available for assignment when relevant. These are instruction packs, not account permissions, and begin with zero usage.

## Develop from source

Install Git, Node **22.12+** (tested version in `.nvmrc`), and Python **3.11** (tested version in `.python-version`). Clone this repository, then follow the platform commands in [installation](docs/install.md#run-from-source).

```bash
git clone https://github.com/bgibson253/GrokPot.git
cd GrokPot
# macOS / Linux
bash setup-mac.sh
npm start
```

The historical script name works on macOS/Linux. Windows uses the PowerShell instructions in the installation guide. Source setup installs local dependencies and builds the UI. Native release installers include Python; source development requires it separately.

Useful commands:

```bash
npm run build             # frontend + platform-appropriate native helper
npm run lint
npm run typecheck
npm run version:check
npm run release:check
npm run doctor -- --environment-only
```

See [release construction and verification](docs/release.md), [platform support](docs/platform-support.md), [tool permissions](docs/tool-permissions.md), [MCP](docs/mcp.md), [extension uploads](docs/extension-upload.md), [skill packages](docs/skill-packages.md), and [connected social providers](docs/connected-social-providers.md).

## Data and clean releases

Application data is stored locally under `~/.agentdesk` (the internal data path retains the original name for compatibility). Electron also maintains its per-user profile. Uninstalling or replacing the application does not deliberately erase your data. Back up before upgrades. A reinstall on a machine with existing data is not a new user profile.

The release is assembled from allowlisted source and a **newly generated synthetic seed**, never by deleting selected rows from someone's personal database. Settings, vaults, keys, account grants, browser profiles, workspaces, imported personal skills, logs and development evidence are excluded. Automated checks verify the seed and first-run state. See [clean-release contract](docs/clean-release.md).

Cloud model calls send task context to the provider you configure. Websites, connectors, imported tools and remote MCP servers contact their own services. Local storage does not make all execution offline; offline operation requires compatible local models and tools.

## Project information

Website: [GrokPot.app](https://GrokPot.app). Support: [Grokpot@proton.me](mailto:Grokpot@proton.me). GrokPot is an independent project, not affiliated with OpenClaw, Nous Research, OpenAI, Anthropic, or xAI/SpaceXAI. Dependency licenses are preserved in the bundled runtime; this repository does not declare an open-source license for the application itself.
