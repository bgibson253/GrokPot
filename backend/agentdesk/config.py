"""Settings persisted to ``<data_dir>/settings.json``.

The data directory defaults to ``~/.agentdesk`` and can be overridden with the
``AGENTDESK_DATA_DIR`` environment variable (used by the tests) or by
``set_data_dir()`` (used by the ``--data-dir`` CLI flag).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

DEFAULT_MODEL = "anthropic:claude-sonnet-4-5"

MASK = "***"

#: Non-``*_api_key`` secrets that ``redacted()`` masks as well.
EXTRA_SECRET_FIELDS: tuple[str, ...] = (
    "twilio_auth_token",
    "telegram_bot_token",
    "discord_bot_token",
    "slack_bot_token",
    "slack_app_token",
    "email_password",
    "api_token",
    "github_token",
    "vercel_token",
    "cloudflare_token",
    "claude_oauth_token",
)

DEFAULT_APPROVAL_KEYWORDS: tuple[str, ...] = (
    "rm -rf",
    "sudo",
    "curl ",
    "wget ",
    "pip install",
    "npm install",
    "git push",
    "payment",
    "purchase",
    "buy ",
)

_lock = threading.RLock()
_data_dir: Path | None = None
_settings: Settings | None = None


class CustomProvider(BaseModel):
    """A user-defined OpenAI-compatible endpoint."""

    id: str = ""
    name: str = ""
    base_url: str = ""
    api_key: str = ""


class ProviderAccount(BaseModel):
    """An extra subscription/key for a provider (v3.3). The legacy single key is ``default``."""

    id: str = ""
    label: str = ""
    api_key: str = ""
    base_url: str = ""
    org_id: str = ""
    enabled: bool = True


class McpServer(BaseModel):
    """An MCP tool server (Stream B consumes this)."""

    id: str = ""
    name: str = ""
    transport: str = "stdio"  # stdio|http
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    requires_approval: bool = False
    agents: Any = "all"  # "all" | [agent_id...]


class Settings(BaseModel):
    """User-editable configuration."""

    default_model: str = DEFAULT_MODEL

    anthropic_api_key: str = ""
    openai_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"

    # --- providers & models (Stream A) ---
    custom_providers: list[CustomProvider] = Field(default_factory=list)
    deepseek_api_key: str = ""
    gemini_api_key: str = ""
    groq_api_key: str = ""
    lmstudio_base_url: str = "http://localhost:1234/v1"
    mistral_api_key: str = ""
    model_favorites: list[str] = Field(default_factory=list)
    openrouter_api_key: str = ""
    tier_models: dict[str, str] = Field(default_factory=dict)
    xai_api_key: str = ""

    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    twilio_allowed_numbers: list[str] = Field(default_factory=list)

    workspace_root: str = ""

    # --- channels / approvals / mcp (Stream B) ---
    approval_keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_APPROVAL_KEYWORDS))
    approval_mode: str = "risky"  # off|risky|all
    approval_notify_channel: str = "chat"
    approval_timeout_seconds: int = 900
    channels_enabled: dict[str, bool] = Field(default_factory=dict)
    discord_allowed_user_ids: list[str] = Field(default_factory=list)
    discord_bot_token: str = ""
    discord_channel_ids: list[str] = Field(default_factory=list)
    email_address: str = ""
    email_allowed_senders: list[str] = Field(default_factory=list)
    email_imap_host: str = ""
    email_imap_port: int = 993
    email_password: str = ""
    email_poll_seconds: int = 60
    email_smtp_host: str = ""
    email_smtp_port: int = 587
    imessage_allowed_handles: list[str] = Field(default_factory=list)
    imessage_enabled: bool = False
    mcp_servers: list[McpServer] = Field(default_factory=list)
    preferred_channel: str = "chat"
    slack_allowed_user_ids: list[str] = Field(default_factory=list)
    slack_app_token: str = ""
    slack_bot_token: str = ""
    telegram_allowed_user_ids: list[str] = Field(default_factory=list)
    telegram_bot_token: str = ""
    twilio_whatsapp_from: str = ""
    # --- end Stream B block ---

    # --- skills (v2.1) ---
    #: Override for the skills folder; empty means ``<data_dir>/skills``.
    skills_root: str = ""
    # --- end skills block ---

    # --- v3: memory, control, safety, budgets, vision, browser, digest (Stream A/B) ---
    #: Memory tools + memory injected into prompts.
    memory_enabled: bool = True
    #: How many memories (pinned first, then most recent) each prompt may include.
    memory_max_items_in_prompt: int = 12
    #: Approximate token budget for one agent loop before older tool output is compacted.
    context_budget_tokens: int = 80000
    #: "local" runs shell commands directly; "docker" runs them in a throwaway container.
    shell_backend: str = "local"
    docker_image: str = "python:3.12-slim"
    #: Docker network for sandboxed shells: "none" (default, safest) or "bridge".
    docker_network: str = "none"
    #: 0 disables. Applies to the sum of all projects for the current calendar month.
    default_task_budget_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    default_task_budget_tokens: int | None = Field(default=None, ge=0)
    budget_downgrade: bool = False
    max_output_tokens: int = Field(default=8192, ge=1, le=32768)
    monthly_budget_usd: float = 0.0
    #: "pause" pauses every project when the budget is hit; "notify" only warns.
    budget_action: str = "pause"
    #: Agents may propose new skills after finishing tasks; proposals wait for review.
    skill_proposals_enabled: bool = True
    auto_accept_skill_proposals: bool = False
    #: In-app / desktop notifications for approvals, failures, budget and proposals.
    notifications_enabled: bool = True
    #: Model used by ``view_image`` when the agent's own model cannot see images ("" = auto).
    vision_model: str = ""
    #: Browser automation tool (Playwright). Off hides the tool from agents.
    browser_enabled: bool = True
    browser_headless: bool = True
    #: Dedicated worker owned by the Emails tab; created on explicit setup.
    email_agent_id: int | None = None
    #: Optional bearer token required for every /api and /ws call when the server is
    #: bound to a non-loopback address. Empty = loopback only, no token.
    api_token: str = ""
    #: Daily digest: the Administrator reviews every project and messages you a summary.
    digest_enabled: bool = False
    digest_cron: str = "0 9 * * *"
    digest_channel: str = "chat"
    # --- end v3 block ---

    # --- v3.1 tools ---
    #: Tool names switched off for every agent (built-in, plug-in, MCP or custom).
    #: ``runtime.tools.tools_for`` drops them and ``execute`` refuses them.
    disabled_tools: list[str] = Field(default_factory=list)
    #: Built-in tools deleted from the user's catalogue and unavailable to agents.
    deleted_builtin_tools: list[str] = Field(default_factory=list)
    # --- end v3.1 block ---

    # --- v3.3: multiple subscriptions per provider + GitHub ---
    #: Extra accounts per provider id: {"anthropic": [ProviderAccount, ...]}. ``default`` = legacy key.
    provider_accounts: dict[str, list[ProviderAccount]] = Field(default_factory=dict)
    #: Per provider: "failover" (default) | "round_robin" | "default".
    provider_strategy: dict[str, str] = Field(default_factory=dict)
    #: GitHub personal access token (repo scope) — secret.
    github_token: str = ""
    github_username: str = ""
    #: Where project repos are cloned; empty = ``<project workspace>/repo``.
    github_clone_root: str = ""
    # --- end v3.3 block ---

    # --- v3.8: built-in local models (SPEC-v3 §30) ---
    #: Where the downloaded llama-server lives; empty = ``<data_dir>/engine``.
    local_engine_dir: str = ""
    #: Where GGUF models live; empty = ``<data_dir>/models``.
    local_models_dir: str = ""
    #: A llama-server you already have: a path, or a full command line (shlex-split).
    local_server_binary: str = ""
    local_port: int = 11435
    #: Context per slot (tokens); the server is started with ``-c context * parallel``.
    local_context: int = 8192
    local_gpu_layers: int = 99
    #: 0 = llama.cpp's own default.
    local_threads: int = 0
    local_parallel: int = 1
    #: False = never launch the server from a chat call; start it from Settings instead.
    local_auto_start: bool = True
    #: Stop the server after this many idle minutes (0 = never).
    local_idle_stop_minutes: int = 30
    local_extra_args: str = ""
    #: Local generation is slow on CPU — much longer than the cloud REQUEST_TIMEOUT.
    local_request_timeout: int = 600
    local_max_downloads: int = 2
    # --- end v3.8 block ---

    # --- v3.9: local server pool (SPEC-v3 §31) ---
    #: How many llama-server instances may run at once; 0 = as many as fit the budget (≤ 8).
    local_max_servers: int = 0
    #: RAM the pool may use, in GB; 0 = 70 % of the machine's RAM.
    local_memory_budget_gb: float = 0.0
    #: Seconds a request waits for a busy instance to free memory before giving up.
    local_admission_timeout: int = 120
    # --- end v3.9 block ---

    # --- v4.0: Vercel (SPEC-v3 §32) ---
    #: Personal access token (``vcp_…``) — secret.
    cloudflare_token: str = ""
    cloudflare_account_id: str = ""
    vercel_token: str = ""
    #: ``""`` = the personal account; a team id scopes every API call (``?teamId=``).
    vercel_team_id: str = ""
    vercel_team_slug: str = ""
    vercel_username: str = ""
    #: Vercel AI Gateway key (``vck_…``) — secret by its ``_api_key`` suffix.
    vercel_ai_gateway_api_key: str = ""
    # --- end v4.0 block ---

    # --- v4.1: import from other agent tools (SPEC-v3 §33) ---
    #: Home overrides per source id (``claude_code``, ``codex``, ``openclaw``, ``hermes``).
    import_paths: dict[str, str] = Field(default_factory=dict)
    #: "Copy into GrokPot" limits (§33.2): per file, in total, and by count. The copy
    #: stops at whichever is hit first and says so; "use the folder in place" has no limit.
    import_copy_max_file_mb: int = 100
    import_copy_max_total_mb: int = 2048
    import_copy_max_files: int = 100_000
    # --- end v4.1 block ---

    # --- v5.0: ChatGPT sign-in via the Codex app-server (SPEC-v3 §34) ---
    #: A path or a full command line; empty = find ``codex`` on PATH. No credentials
    #: live here — the ChatGPT sign-in stays in Codex's own store.
    codex_binary: str = ""
    #: Whether Codex's sandbox may reach the network while it works on a turn.
    codex_network_access: bool = True
    #: Confine native Codex writes to its workspace; network-off also requires this sandbox.
    codex_workspace_only: bool = False
    #: Reasoning effort override ("" = the model's default).
    codex_effort: str = ""
    #: Start the app-server on demand (off = start it only from Settings).
    codex_auto_start: bool = True
    # --- end v5.0 block ---

    # --- v5.1: Claude subscription via the Claude Code CLI ---
    #: A path or a full command line; empty = find ``claude`` on PATH.
    claude_binary: str = ""
    #: A long-lived token from ``claude setup-token`` — secret. Empty = use the sign-in
    #: Claude Code already holds on this machine (``claude`` → ``/login``).
    claude_oauth_token: str = ""
    # --- end v5.1 block ---

    def resolved_workspace_root(self) -> Path:
        root = Path(self.workspace_root).expanduser() if self.workspace_root else data_dir() / "workspaces"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def resolved_skills_root(self) -> Path:
        root = Path(self.skills_root).expanduser() if self.skills_root else data_dir() / "skills"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def secret_fields(self) -> list[str]:
        return sorted(
            {name for name in type(self).model_fields if name.endswith("_api_key")}
            | {name for name in EXTRA_SECRET_FIELDS if name in type(self).model_fields}
        )

    def custom_provider(self, provider_id: str) -> CustomProvider | None:
        for entry in self.custom_providers:
            if (entry.id or "").strip().lower() == (provider_id or "").strip().lower():
                return entry
        return None

    def redacted(self) -> dict[str, Any]:
        """Settings for the UI: secrets are replaced by a boolean-ish marker.

        MCP environment and header values are masked too. Updates and connection
        tests resolve unchanged masks against the saved server, by ID and key.
        """
        data = self.model_dump()
        for key in self.secret_fields():
            data[key] = MASK if data.get(key) else ""
        for entry in data.get("custom_providers") or []:
            if isinstance(entry, dict):
                entry["api_key"] = MASK if entry.get("api_key") else ""
        for accounts in (data.get("provider_accounts") or {}).values():
            for entry in accounts or []:
                if isinstance(entry, dict):
                    entry["api_key"] = MASK if entry.get("api_key") else ""
        for server in data.get("mcp_servers") or []:
            for field in ("env", "headers"):
                server[field] = {key: MASK if value else "" for key, value in server[field].items()}
        return data

    def accounts_for(self, provider_id: str) -> list[ProviderAccount]:
        return list(self.provider_accounts.get((provider_id or "").strip().lower(), []))

    def account(self, provider_id: str, account_id: str) -> ProviderAccount | None:
        for entry in self.accounts_for(provider_id):
            if (entry.id or "").strip().lower() == (account_id or "").strip().lower():
                return entry
        return None


def set_data_dir(path: str | os.PathLike[str] | None) -> Path:
    """Override the data directory and drop any cached settings."""
    global _data_dir, _settings
    with _lock:
        _data_dir = Path(path).expanduser().resolve() if path else None
        _settings = None
    return data_dir()


def data_dir() -> Path:
    with _lock:
        if _data_dir is not None:
            base = _data_dir
        else:
            env = os.environ.get("AGENTDESK_DATA_DIR")
            base = Path(env).expanduser() if env else Path.home() / ".agentdesk"
    base.mkdir(parents=True, exist_ok=True)
    return base


def settings_path() -> Path:
    return data_dir() / "settings.json"


def db_path() -> Path:
    return data_dir() / "agentdesk.db"


def load_settings(force: bool = False) -> Settings:
    global _settings
    with _lock:
        if _settings is not None and not force:
            return _settings
        path = settings_path()
        if path.exists():
            try:
                raw = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                raw = {}
            loaded = Settings.model_validate(raw if isinstance(raw, dict) else {})
            # Existing installations may have written provider credentials with
            # the process umask (often 0644). Repair that on the next load.
            if os.name != "nt":
                path.chmod(0o600)
            _settings = loaded
        else:
            _settings = Settings()
            _write(_settings)
        return _settings


def get_settings() -> Settings:
    return load_settings()


def save_settings(settings: Settings) -> Settings:
    global _settings
    with _lock:
        _write(settings)
        _settings = settings
        return settings


def update_settings(patch: dict[str, Any]) -> Settings:
    """Merge a partial update; ``"***"`` placeholders keep the stored secret.

    Read-modify-write under the lock: channels auto-pair their first user from their
    own tasks, so two updates can otherwise land at the same time and one is lost.
    """
    with _lock:
        existing = load_settings()
        current = existing.model_dump()
        for key, value in patch.items():
            if key not in Settings.model_fields or value is None:
                continue
            if value == MASK:
                continue
            if key == "custom_providers":
                current[key] = _merge_custom_providers(existing, value)
                continue
            if key == "provider_accounts":
                current[key] = _merge_provider_accounts(existing, value)
                continue
            if key == "mcp_servers" and isinstance(value, list):
                current[key] = [merge_mcp_server(entry, existing) for entry in value]
                continue
            current[key] = value
        return save_settings(Settings.model_validate(current))


def merge_mcp_server(incoming: Any, existing: Settings | None = None) -> dict[str, Any]:
    """Resolve masked MCP values without changing saved settings (also for tests)."""
    data = incoming.model_dump() if isinstance(incoming, McpServer) else dict(incoming)
    settings = existing if existing is not None else get_settings()
    previous = next((server for server in settings.mcp_servers if server.id == data.get("id")), None)
    for field in ("env", "headers"):
        if field not in data:
            if previous is not None:
                data[field] = dict(getattr(previous, field))
            continue
        old = getattr(previous, field) if previous is not None else {}
        data[field] = {key: old.get(key, "") if value == MASK else value
                       for key, value in (data[field] or {}).items()}
    return data


def _merge_custom_providers(existing: Settings, incoming: Any) -> list[dict[str, Any]]:
    """Keep a custom provider's stored key when the client sends the mask."""
    if not isinstance(incoming, list):
        return [p.model_dump() for p in existing.custom_providers]
    merged: list[dict[str, Any]] = []
    for entry in incoming:
        if isinstance(entry, CustomProvider):
            entry = entry.model_dump()
        if not isinstance(entry, dict):
            continue
        data = dict(entry)
        if data.get("api_key") in (MASK, None):
            previous = existing.custom_provider(str(data.get("id") or ""))
            data["api_key"] = previous.api_key if previous else ""
        merged.append(data)
    return merged


def _merge_provider_accounts(existing: Settings, incoming: Any) -> dict[str, list[dict[str, Any]]]:
    """Keep an account's stored key when the client sends the mask (matched by provider+id)."""
    if not isinstance(incoming, dict):
        return {k: [a.model_dump() for a in v] for k, v in existing.provider_accounts.items()}
    merged: dict[str, list[dict[str, Any]]] = {}
    for provider_id, accounts in incoming.items():
        pid = str(provider_id or "").strip().lower()
        if not pid or not isinstance(accounts, list):
            continue
        rows: list[dict[str, Any]] = []
        for entry in accounts:
            if isinstance(entry, ProviderAccount):
                entry = entry.model_dump()
            if not isinstance(entry, dict):
                continue
            data = dict(entry)
            if data.get("api_key") in (MASK, None):
                previous = existing.account(pid, str(data.get("id") or ""))
                data["api_key"] = previous.api_key if previous else ""
            rows.append(data)
        merged[pid] = rows
    return merged


def _write(settings: Settings) -> None:
    """Persist settings.json atomically — a truncated file loses every API key."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        # mkstemp uses exclusive creation and mode 0600. A predictable .tmp file
        # could be readable to other users or replaced with a symlink.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(settings.model_dump(), handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
