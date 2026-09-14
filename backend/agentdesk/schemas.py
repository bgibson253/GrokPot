"""Pydantic request models and ORM -> dict serialisers."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator

from .models import (
    iso_utc,
    Agent,
    Approval,
    ChannelBinding,
    Checkpoint,
    CronJob,
    CustomTool,
    Deployment,
    Memory,
    Message,
    Plan,
    Project,
    Skill,
    SkillProposal,
    Task,
    Usage,
    Trace,
    Workflow,
    WorkflowRun,
)

# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #


class ChatImage(BaseModel):
    """One camera frame (or pasted picture) sent with a chat turn: base64 bytes."""

    media_type: Literal["image/png", "image/jpeg", "image/gif", "image/webp"] = "image/jpeg"
    data: str = Field(min_length=1, max_length=8_000_000)


class ChatIn(BaseModel):
    text: str
    channel: Literal["chat", "voice", "sms"] = "chat"
    #: Camera frames go to the model with the text and are never stored (see
    #: ``runtime.concierge``); at most a handful per turn.
    images: list[ChatImage] = Field(default_factory=list, max_length=4)


class ChatOut(BaseModel):
    reply: str
    message_id: int


class ProjectCustomAgent(BaseModel):
    key: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    template: str = Field(min_length=1, max_length=100)
    skills: list[str] | None = Field(default=None, max_length=500)
    disabled_tools: list[str] | None = Field(default=None, max_length=1000)
    custom_tools: list[str] | None = Field(default=None, max_length=500)


class ProjectSocialAssignment(BaseModel):
    account_id: str = Field(min_length=1, max_length=100)
    agent_keys: list[str] = Field(min_length=1, max_length=32)


class ProjectCreate(BaseModel):
    name: str
    goal: str = ""
    #: Guided creation uses a server-owned starter id. Blank keeps the original
    #: Administrator-planned free-form creation path.
    starter_id: str = ""
    custom_agents: list[ProjectCustomAgent] = Field(default_factory=list, max_length=16)
    reference_urls: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("reference_urls")
    @classmethod
    def validate_reference_urls(cls, values: list[str]) -> list[str]:
        result = []
        for value in values:
            value = value.strip()
            if len(value) > 2048 or any(char.isspace() for char in value):
                raise ValueError("Reference links must be HTTP(S) URLs of at most 2048 characters.")
            parsed = HttpUrl(value)
            if parsed.username or parsed.password:
                raise ValueError("Reference links must not contain login credentials.")
            if value not in result:
                result.append(value)
        return result

    social_accounts: list[ProjectSocialAssignment] = Field(default_factory=list, max_length=100)
    #: A guided website can create/link its Vercel project after GitHub is attached.
    cloudflare: bool = False
    vercel: bool = False
    #: v3.7 §28: a general project is a bucket with no Project Lead.
    general: bool = False
    # --- v3.3 §25 repos: link (and clone) a GitHub repo as the project is created ---
    #: ``https://github.com/owner/name``, ``git@github.com:owner/name.git`` or ``owner/name``.
    repo_url: str = ""
    repo_branch: str = ""


class ProjectPatch(BaseModel):
    max_parallel_agents: int | None = Field(default=None, ge=1, le=64)
    name: str | None = None
    goal: str | None = None
    status: Literal["planning", "active", "paused", "done"] | None = None
    #: v3 budgets. Sending ``null`` explicitly clears the cap (the router checks
    #: ``model_fields_set``, so an omitted field still means "leave it alone").
    budget_usd: float | None = None
    # --- v3.3 §25 repos ---
    #: Re-link the project to another repository, or switch the branch it tracks.
    #: ``POST /api/projects/{id}/repo`` is the richer path (it can clone too).
    repo_url: str | None = None
    repo_branch: str | None = None
    # --- v3.7 §28 leads ---
    #: A general project has no Project Lead (marking one general leaves an existing
    #: lead alone — delete it if you no longer want it).
    is_general: bool | None = None


class AgentPatch(BaseModel):
    per_task_budget_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    per_task_budget_tokens: int | None = Field(default=None, ge=0)
    recommended_tier: Literal["frontier", "standard", "fast", "local"] | None = None
    parent_agent_id: int | None = None
    model: str | None = None
    #: v5.1: "" | low | medium | high | xhigh | max
    effort: str | None = None
    name: str | None = None
    role: str | None = None
    system_prompt: str | None = None
    skills: list[str] | None = None
    # --- v3.1 tools ---
    #: Built-in / plug-in tool names this agent must not get.
    disabled_tools: list[str] | None = None
    #: Slugs of the custom tools attached to this agent.
    custom_tools: list[str] | None = None


class AgentCopy(BaseModel):
    """``POST /agents/{id}/copy`` — duplicate an agent's configuration into a project."""

    project_id: int
    #: Blank keeps the source name (suffixed when the target project already has it).
    name: str | None = None


class TaskCreate(BaseModel):
    depends_on: list[int] = Field(default_factory=list, max_length=100)
    parent_task_id: int | None = Field(default=None, gt=0)
    priority: int = Field(default=0, ge=-100, le=100)
    on_failure: Literal["fail", "continue"] = "fail"
    budget_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    budget_tokens: int | None = Field(default=None, ge=0)

    title: str
    instructions: str = ""


class CronCreate(BaseModel):
    cron_expr: str
    instructions: str = ""


class CronPatch(BaseModel):
    enabled: bool | None = None
    cron_expr: str | None = None
    instructions: str | None = None


class SettingsPatch(BaseModel):
    default_task_budget_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    default_task_budget_tokens: int | None = Field(default=None, ge=0)
    budget_downgrade: bool | None = None
    max_output_tokens: int | None = Field(default=None, ge=1, le=32768)

    default_model: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    ollama_base_url: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None
    twilio_allowed_numbers: list[str] | None = None
    workspace_root: str | None = None

    # --- providers & models (Stream A) ---
    custom_providers: list[dict[str, Any]] | None = None
    deepseek_api_key: str | None = None
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    lmstudio_base_url: str | None = None
    mistral_api_key: str | None = None
    model_favorites: list[str] | None = None
    openrouter_api_key: str | None = None
    tier_models: dict[str, str] | None = None
    xai_api_key: str | None = None

    # --- channels / approvals / mcp (Stream B) ---
    approval_keywords: list[str] | None = None
    approval_mode: Literal["off", "risky", "all"] | None = None
    approval_notify_channel: str | None = None
    approval_timeout_seconds: int | None = None
    channels_enabled: dict[str, bool] | None = None
    discord_allowed_user_ids: list[str] | None = None
    discord_bot_token: str | None = None
    discord_channel_ids: list[str] | None = None
    email_address: str | None = None
    email_allowed_senders: list[str] | None = None
    email_imap_host: str | None = None
    email_imap_port: int | None = None
    email_password: str | None = None
    email_poll_seconds: int | None = None
    email_smtp_host: str | None = None
    email_smtp_port: int | None = None
    imessage_allowed_handles: list[str] | None = None
    imessage_enabled: bool | None = None
    mcp_servers: list[dict[str, Any]] | None = None
    preferred_channel: str | None = None
    slack_allowed_user_ids: list[str] | None = None
    slack_app_token: str | None = None
    slack_bot_token: str | None = None
    telegram_allowed_user_ids: list[str] | None = None
    telegram_bot_token: str | None = None
    twilio_whatsapp_from: str | None = None
    # --- end Stream B block ---

    # --- skills (v2.1) ---
    skills_root: str | None = None
    # --- v3 ---
    memory_enabled: bool | None = None
    memory_max_items_in_prompt: int | None = None
    context_budget_tokens: int | None = None
    shell_backend: str | None = None
    docker_image: str | None = None
    docker_network: str | None = None
    monthly_budget_usd: float | None = None
    budget_action: str | None = None
    skill_proposals_enabled: bool | None = None
    auto_accept_skill_proposals: bool | None = None
    notifications_enabled: bool | None = None
    vision_model: str | None = None
    browser_enabled: bool | None = None
    browser_headless: bool | None = None
    api_token: str | None = None
    digest_enabled: bool | None = None
    digest_cron: str | None = None
    digest_channel: str | None = None
    # --- v3.3 ---
    provider_accounts: dict[str, list[dict[str, Any]]] | None = None
    provider_strategy: dict[str, str] | None = None
    github_token: str | None = None
    github_username: str | None = None
    github_clone_root: str | None = None
    # --- v3.1 tools ---
    disabled_tools: list[str] | None = None
    # --- v3.8 built-in local models (SPEC-v3 §30) ---
    local_engine_dir: str | None = None
    local_models_dir: str | None = None
    local_server_binary: str | None = None
    local_port: int | None = None
    local_context: int | None = None
    local_gpu_layers: int | None = None
    local_threads: int | None = None
    local_parallel: int | None = None
    local_auto_start: bool | None = None
    local_idle_stop_minutes: int | None = None
    local_extra_args: str | None = None
    local_request_timeout: int | None = None
    local_max_downloads: int | None = None
    # --- v3.9 local server pool (SPEC-v3 §31) ---
    local_max_servers: int | None = None
    local_memory_budget_gb: float | None = None
    local_admission_timeout: int | None = None
    # --- v4.0 Vercel (SPEC-v3 §32) ---
    vercel_token: str | None = None
    vercel_team_id: str | None = None
    vercel_team_slug: str | None = None
    vercel_username: str | None = None
    vercel_ai_gateway_api_key: str | None = None
    # --- v4.1 import (SPEC-v3 §33) ---
    import_paths: dict[str, str] | None = None
    import_copy_max_file_mb: int | None = None
    import_copy_max_total_mb: int | None = None
    import_copy_max_files: int | None = None
    # --- v5.0 ChatGPT sign-in (SPEC-v3 §34) ---
    codex_binary: str | None = None
    codex_network_access: bool | None = None
    codex_workspace_only: bool | None = None
    codex_effort: str | None = None
    codex_auto_start: bool | None = None
    # --- v5.1 Claude subscription (Claude Code) ---
    claude_binary: str | None = None
    claude_oauth_token: str | None = None
    # --- end skills block ---


class SkillCreate(BaseModel):
    name: str
    description: str = ""
    body: str = ""
    tags: list[str] = Field(default_factory=list)
    version: str = "1"
    scope: Literal["all", "assigned"] = "assigned"
    enabled: bool = True


class SkillUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    body: str | None = None
    tags: list[str] | None = None
    version: str | None = None
    enabled: bool | None = None
    scope: Literal["all", "assigned"] | None = None


class SkillImport(BaseModel):
    url: str = ""
    text: str = ""


class BindingCreate(BaseModel):
    channel_id: str
    thread_key: str


class ApprovalDecision(BaseModel):
    note: str = ""


class TwilioSend(BaseModel):
    to: str
    body: str


class PlanCreate(BaseModel):
    markdown: str = ""
    json_data: dict[str, Any] = Field(default_factory=dict)


# --- v3: memory & skill proposals ------------------------------------------- #


class MemoryCreate(BaseModel):
    scope: str = "global"
    key: str = ""
    content: str
    tags: list[str] = Field(default_factory=list)
    pinned: bool = False
    source: str | None = None


class MemoryUpdate(BaseModel):
    scope: str | None = None
    key: str | None = None
    content: str | None = None
    tags: list[str] | None = None
    pinned: bool | None = None


class ProposalEdits(BaseModel):
    name: str | None = None
    description: str | None = None
    body: str | None = None


class ProposalAccept(BaseModel):
    edits: ProposalEdits | None = None


# --- v3.1: custom tools (§19) ----------------------------------------------- #

ToolKind = Literal["http", "script"]
#: v3.7 §28: ``lead`` is accepted everywhere ``worker`` is.
AgentKind = Literal["worker", "lead", "administrator", "concierge"]


class CustomToolCreate(BaseModel):
    name: str
    description: str = ""
    kind: ToolKind = "http"
    slug: str | None = None
    #: v3.2 §22: display name, emoji icon and the markdown body of ``TOOL.md``.
    title: str | None = None
    icon: str | None = None
    body: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    scope: Literal["all", "assigned"] = "assigned"
    kinds: list[AgentKind] = Field(default_factory=lambda: ["worker", "lead", "administrator"])
    enabled: bool = True
    requires_approval: bool = False
    timeout_seconds: int = 60


class CustomToolUpdate(BaseModel):
    name: str | None = None
    title: str | None = None
    icon: str | None = None
    body: str | None = None
    description: str | None = None
    kind: ToolKind | None = None
    parameters: dict[str, Any] | None = None
    config: dict[str, Any] | None = None
    scope: Literal["all", "assigned"] | None = None
    kinds: list[AgentKind] | None = None
    enabled: bool | None = None
    requires_approval: bool | None = None
    timeout_seconds: int | None = None


class CustomToolTest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolMarkdown(BaseModel):
    """``PUT /api/tools/custom/{slug}/markdown`` — the raw ``TOOL.md`` (v3.2 §22)."""

    text: str


# --- v3.6: workflows (§27.5) ------------------------------------------------- #

WorkflowStatus = Literal["active", "paused", "draft"]


class WorkflowCreate(BaseModel):
    """``POST /api/projects/{id}/workflows``.

    ``template`` (``blank``/``linear``/``review-loop``/``parallel-merge``) builds a
    starter graph from the project's agents when ``graph`` is not given.
    """

    name: str
    description: str = ""
    trigger: dict[str, Any] | None = None
    graph: dict[str, Any] | None = None
    template: str = ""


class WorkflowUpdate(BaseModel):
    """``PUT /api/workflows/{id}`` — every field optional; the graph is validated."""

    name: str | None = None
    description: str | None = None
    trigger: dict[str, Any] | None = None
    graph: dict[str, Any] | None = None
    status: WorkflowStatus | None = None


class WorkflowGraphIn(BaseModel):
    """``POST /api/workflows/{id}/validate``."""

    graph: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Serialisers
# --------------------------------------------------------------------------- #


def _iso(value: datetime | None) -> str | None:
    return iso_utc(value)


def json_list(raw: str | None) -> list[str]:
    """Parse a ``TEXT`` column holding a JSON list of strings, tolerating junk."""
    try:
        parsed = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if str(item).strip()]


def agent_dict(agent: Agent) -> dict[str, Any]:
    from .providers import registry

    slugs = json_list(getattr(agent, "skills_json", None))
    payload = {
        **registry.describe_model({"model": agent.model, "recommended_tier": agent.recommended_tier}),
        "id": agent.id,
        "project_id": agent.project_id,
        "kind": agent.kind,
        "parent_agent_id": agent.parent_agent_id,
        "name": agent.name,
        "role": agent.role,
        "system_prompt": agent.system_prompt,
        "model": agent.model,
        "effort": agent.effort or "",
        "recommended_tier": agent.recommended_tier,
        "rationale": agent.rationale,
        "status": agent.status,
        "status_detail": agent.status_detail,
        "waiting_on_agent_id": agent.waiting_on_agent_id,
        "per_task_budget_usd": agent.per_task_budget_usd,
        "per_task_budget_tokens": agent.per_task_budget_tokens,
        "last_error": json_object(getattr(agent, "last_error_json", None)) or None,
        # v3 control. ``getattr`` because a database from before the migration ran can
        # still hand back an instance without these attributes loaded.
        "paused": bool(getattr(agent, "paused", False)),
        "paused_by_project": bool(getattr(agent, "paused_by_project", False)),
        "skills": slugs,
        "effective_skills": _effective_skills(agent, slugs),
        # v3.1 tools (§18).
        "disabled_tools": json_list(getattr(agent, "disabled_tools_json", None)),
        "custom_tools": json_list(getattr(agent, "custom_tools_json", None)),
        "created_at": _iso(agent.created_at),
    }
    payload["effective_tools"] = _effective_tools(payload)
    return payload


def _effective_tools(agent: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{name, group, source}]`` — exactly what ``tools.tools_for`` would hand the model.

    Imported here rather than at module scope: ``runtime.tools`` imports ``store``, which
    imports this module, so a top-level import would be a cycle. Never raises — a tool
    registry problem must not make an agent payload unserialisable.
    """
    try:
        from .runtime import tools as tools_runtime

        return tools_runtime.effective_tools(agent)
    except Exception:  # noqa: BLE001 - listing tools must never break an agent payload
        return []


def _effective_skills(agent: Agent, slugs: list[str]) -> list[dict[str, Any]]:
    """``[{slug,name,description}]`` = attached ∪ every enabled skill with scope ``all``.

    Read through the agent's own session, so every ``agent_dict`` caller gets it for
    free; a detached instance (or a database without the table yet) degrades to ``[]``.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import object_session

    session = object_session(agent)
    if session is None:
        return []
    try:
        rows = list(session.scalars(select(Skill).where(Skill.enabled.is_(True)).order_by(Skill.name, Skill.slug)))
    except Exception:  # noqa: BLE001 - listing skills must never break an agent payload
        return []
    wanted = {s.lower() for s in slugs}
    return [
        {"slug": row.slug, "name": row.name or row.slug, "description": row.description, "scope": row.scope}
        for row in rows
        if row.scope == "all" or row.slug.lower() in wanted
    ]


def plan_dict(plan: Plan) -> dict[str, Any]:
    try:
        parsed = json.loads(plan.json_text or "{}")
    except json.JSONDecodeError:
        parsed = {}
    return {
        "id": plan.id,
        "project_id": plan.project_id,
        "version": plan.version,
        "markdown": plan.markdown,
        "json": parsed,
        "created_at": _iso(plan.created_at),
    }


def project_dict(project: Project) -> dict[str, Any]:
    budget = getattr(project, "budget_usd", None)
    return {
        "id": project.id,
        "name": project.name,
        "goal": project.goal,
        "status": project.status,
        "workspace_path": project.workspace_path,
        # v3 budgets: ``spend_month_usd`` is added by store.build_state / the routers,
        # which have the usage rows to sum.
        "budget_usd": float(budget) if budget is not None else None,
        "max_parallel_agents": project.max_parallel_agents,
        # --- v3.3 §25 repos: every ``project`` event carries the repo so the header
        # chip and the Repo tab can render without a second request.
        "repo_url": getattr(project, "repo_url", "") or "",
        "repo_branch": getattr(project, "repo_branch", "") or "",
        "repo_path": getattr(project, "repo_path", "") or "",
        "repo_status": json_object(getattr(project, "repo_status_json", "") or "{}"),
        # --- v3.7 §28 leads: the tree, the overview card and the right-click menu all
        # read these two straight off the project entry.
        "is_general": bool(getattr(project, "is_general", False)),
        "lead_agent_id": getattr(project, "lead_agent_id", None),
        # --- v4.0 §32 Vercel: the header chip and the overview card read these. The
        # latest deployment's state comes from the project's own session (like
        # ``_effective_skills``), so every ``project`` event and ``/api/state`` entry
        # carries it without a second query by the caller.
        "cloudflare_project_name": getattr(project, "cloudflare_project_name", "") or "",
        "cloudflare_account_id": getattr(project, "cloudflare_account_id", "") or "",
        "cloudflare_deploy_root": getattr(project, "cloudflare_deploy_root", "") or "",
        "cloudflare_url": getattr(project, "cloudflare_url", "") or "",
        "vercel_project_id": getattr(project, "vercel_project_id", "") or "",
        "vercel_project_name": getattr(project, "vercel_project_name", "") or "",
        "vercel_url": getattr(project, "vercel_url", "") or "",
        "vercel_state": _latest_deployment_state(project),
        "created_at": _iso(project.created_at),
    }


def _latest_deployment_state(project: Project) -> str | None:
    """The state of the project's most recent deployment (v4.0 §32), or ``None``.

    Read through the project's own session so every ``project_dict`` caller gets it
    for free; a detached instance (or a database without the table yet) degrades to
    ``None`` rather than breaking the payload.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import object_session

    session = object_session(project)
    if session is None or project.id is None:
        return None
    try:
        state = session.scalars(
            select(Deployment.state)
            .where(Deployment.project_id == project.id)
            .order_by(Deployment.created_at.desc(), Deployment.id.desc())
            .limit(1)
        ).first()
    except Exception:  # noqa: BLE001 - a missing table must never break a project payload
        return None
    return str(state) if state else None


def task_dict(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "project_id": task.project_id,
        "agent_id": task.agent_id,
        "title": task.title,
        "instructions": task.instructions,
        "origin": json.loads(task.origin_json or "{}"),
        "status": task.status,
        "result": task.result,
        "created_at": _iso(task.created_at),
        "finished_at": _iso(task.finished_at),
        "depends_on": json.loads(task.depends_on_json or "[]"),
        "blocked_on": json.loads(task.blocked_on_json or "[]"),
        "parent_task_id": task.parent_task_id,
        "priority": task.priority,
        "on_failure": task.on_failure,
        "budget_usd": task.budget_usd,
        "budget_tokens": task.budget_tokens,
        "resume": bool(task.resume),
    }


def trace_dict(trace: Trace) -> dict[str, Any]:
    try:
        meta = json.loads(trace.meta_json or "{}")
    except Exception:
        meta = {}
    return {
        "id": trace.id,
        "agent_id": trace.agent_id,
        "task_id": trace.task_id,
        "project_id": trace.project_id,
        "kind": trace.kind,
        "content": trace.content,
        "meta": meta,
        "created_at": _iso(trace.created_at),
    }


def message_dict(message: Message) -> dict[str, Any]:
    return {
        "id": message.id,
        "project_id": message.project_id,
        "from_agent_id": message.from_agent_id,
        "to_agent_id": message.to_agent_id,
        "channel": message.channel,
        "role": message.role,
        "content": message.content,
        "created_at": _iso(message.created_at),
    }


def usage_dict(row: Usage) -> dict[str, Any]:
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "project_id": row.project_id,
        "task_id": row.task_id,
        "provider": row.provider,
        "model": row.model,
        # v3.3 §24: which subscription of the provider was billed.
        "account": row.account or "default",
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cached_tokens": row.cached_tokens,
        "cost_usd": row.cost_usd,
        "tier": row.tier,
        "budget_remaining": row.budget_remaining,
        "created_at": _iso(row.created_at),
    }


def binding_dict(binding: ChannelBinding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "channel_id": binding.channel_id,
        "thread_key": binding.thread_key,
        "agent_id": binding.agent_id,
        "created_at": _iso(binding.created_at),
    }


def approval_dict(approval: Approval) -> dict[str, Any]:
    try:
        arguments = json.loads(approval.arguments_json or "{}")
    except json.JSONDecodeError:
        arguments = {}
    return {
        "id": approval.id,
        "agent_id": approval.agent_id,
        "project_id": approval.project_id,
        "task_id": approval.task_id,
        "tool": approval.tool,
        "arguments": arguments,
        "reason": approval.reason,
        "status": approval.status,
        "note": approval.note,
        "created_at": _iso(approval.created_at),
        "decided_at": _iso(approval.decided_at),
        "decided_via": approval.decided_via,
    }


def skill_dict(skill: Skill) -> dict[str, Any]:
    return {
        "id": skill.id,
        "slug": skill.slug,
        "name": skill.name or skill.slug,
        "description": skill.description,
        "body": skill.body,
        "tags": json_list(skill.tags_json),
        "version": skill.version,
        "source": skill.source,
        "source_url": skill.source_url,
        "path": skill.path,
        "enabled": bool(skill.enabled),
        "scope": skill.scope,
        "created_at": _iso(skill.created_at),
        "updated_at": _iso(skill.updated_at),
        # v5.2 usage tracking; ``getattr`` for an instance loaded before the migration.
        "use_count": int(getattr(skill, "use_count", 0) or 0),
        "last_used_at": _iso(getattr(skill, "last_used_at", None)),
    }


def memory_dict(memory: Memory) -> dict[str, Any]:
    return {
        "id": memory.id,
        "scope": memory.scope,
        "key": memory.key or "",
        "content": memory.content,
        "tags": json_list(memory.tags_json),
        "source": memory.source,
        "pinned": bool(memory.pinned),
        "created_at": _iso(memory.created_at),
        "updated_at": _iso(memory.updated_at),
        "last_used_at": _iso(memory.last_used_at),
    }


def proposal_dict(proposal: SkillProposal) -> dict[str, Any]:
    return {
        "id": proposal.id,
        "slug": proposal.slug,
        "name": proposal.name or proposal.slug,
        "description": proposal.description,
        "body": proposal.body,
        "rationale": proposal.rationale,
        "proposed_by_agent_id": proposal.proposed_by_agent_id,
        "project_id": proposal.project_id,
        "status": proposal.status,
        "existing_slug": proposal.existing_slug,
        "created_at": _iso(proposal.created_at),
        "decided_at": _iso(proposal.decided_at),
    }


def json_object(raw: str | None) -> dict[str, Any]:
    """Parse a ``TEXT`` column holding a JSON object, tolerating junk (v3.1)."""
    try:
        parsed = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def custom_tool_dict(tool: CustomTool) -> dict[str, Any]:
    """``CustomToolDict`` — the shape ``/api/tools`` and ``/api/tools/custom`` return."""
    from .runtime import custom_tools as custom_runtime

    slug = tool.slug
    return {
        "id": tool.id,
        "slug": slug,
        "name": tool.name or slug,
        # v3.2 §22: the tile's label and picture. `icon` is either an emoji or a URL
        # serving the image the user uploaded into the tool's folder.
        "title": custom_runtime.default_title(slug, getattr(tool, "title", "") or tool.name or ""),
        "icon": custom_runtime.icon_payload(slug, getattr(tool, "icon", "")),
        "description": tool.description,
        "body": getattr(tool, "body", "") or "",
        "kind": tool.kind,
        "parameters": json_object(tool.parameters_json),
        "config": json_object(tool.config_json),
        "scope": tool.scope,
        "kinds": json_list(tool.kinds_json),
        "enabled": bool(tool.enabled),
        "requires_approval": bool(tool.requires_approval),
        "timeout_seconds": int(tool.timeout_seconds or 60),
        "use_count": int(tool.use_count or 0),
        "created_at": _iso(tool.created_at),
        "updated_at": _iso(tool.updated_at),
        "last_used_at": _iso(tool.last_used_at),
        # Not columns: where the folder and its TOOL.md live, and whether this is one of
        # the shipped examples (the UI shows those with a "disabled on purpose" note).
        "path": str(custom_runtime.tool_path(slug)),
        "markdown_path": str(custom_runtime.markdown_path(slug)),
        "starter": slug in custom_runtime.STARTER_SLUGS,
    }


def cron_dict(job: CronJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "agent_id": job.agent_id,
        "cron_expr": job.cron_expr,
        "human_freq": job.human_freq,
        "instructions": job.instructions,
        "enabled": job.enabled,
        # v3.6 §27.3: false while an Administrator-proposed schedule waits for the user.
        # ``getattr`` because a database from before the migration ran can hand back an
        # instance without the column loaded.
        "approved": bool(getattr(job, "approved", True)),
        "last_run_at": _iso(job.last_run_at),
        "next_run_at": _iso(job.next_run_at),
        "created_at": _iso(job.created_at),
    }


# --- v3.6 §27.5: workflows -------------------------------------------------- #


def workflow_dict(
    workflow: Workflow,
    last_run: dict[str, Any] | None = None,
    runs_count: int = 0,
) -> dict[str, Any]:
    """``WorkflowDict`` — exactly what every workflow endpoint and WS event carries."""
    return {
        "id": workflow.id,
        "project_id": workflow.project_id,
        "name": workflow.name,
        "description": workflow.description or "",
        "trigger": json_object(workflow.trigger_json) or {"type": "manual"},
        "graph": _graph_object(workflow.graph_json),
        "status": workflow.status,
        "version": int(workflow.version or 1),
        "created_by": workflow.created_by or "user",
        "schedule_approved": bool(workflow.schedule_approved),
        "created_at": _iso(workflow.created_at),
        "updated_at": _iso(workflow.updated_at),
        "last_run_at": _iso(workflow.last_run_at),
        "last_run": last_run,
        "runs_count": int(runs_count or 0),
    }


def _graph_object(raw: str | None) -> dict[str, Any]:
    """``{"nodes": [...], "edges": [...]}``, whatever junk the column holds."""
    parsed = json_object(raw)
    nodes = parsed.get("nodes")
    edges = parsed.get("edges")
    return {
        "nodes": [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else [],
        "edges": [e for e in edges if isinstance(e, dict)] if isinstance(edges, list) else [],
    }


def workflow_run_dict(run: WorkflowRun) -> dict[str, Any]:
    """``WorkflowRunDict`` — the run overlay the editor draws."""
    state = json_object(run.state_json)
    nodes = state.get("nodes")
    outputs = state.get("outputs")
    current = state.get("current")
    return {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "project_id": run.project_id,
        "status": run.status,
        "trigger": run.trigger or "manual",
        "state": {
            "nodes": nodes if isinstance(nodes, dict) else {},
            "outputs": outputs if isinstance(outputs, dict) else {},
            "current": [str(n) for n in current] if isinstance(current, list) else [],
        },
        "error": run.error or "",
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
    }


# --- v3.7 §29: rollback ----------------------------------------------------- #


def checkpoint_dict(
    row: Checkpoint, agent_name: str = "", task_title: str = ""
) -> dict[str, Any]:
    """``CheckpointDict`` — one row of the History timeline.

    ``agent_name``/``task_title`` are resolved by the caller (``store`` has the session)
    so the payload reads without a second request.
    """
    return {
        "id": row.id,
        "project_id": row.project_id,
        "task_id": row.task_id,
        "agent_id": row.agent_id,
        "agent_name": agent_name,
        "task_title": task_title,
        "phase": row.phase,
        "label": row.label or "",
        "commit_sha": row.commit_sha or "",
        "repo_head": row.repo_head,
        "repo_stash": row.repo_stash,
        "repo_branch": row.repo_branch,
        "files_changed": int(row.files_changed or 0),
        "summary": row.summary or "",
        "created_at": _iso(row.created_at),
    }


# --- v4.0 §32: Vercel deployments ------------------------------------------- #


def deployment_dict(row: Deployment, agent_name: str = "") -> dict[str, Any]:
    """``DeploymentRow`` — what every deployment endpoint, tool result and WS event carries.

    ``agent_name`` is resolved by the caller (``store`` has the session) so the row reads
    without a second request; ``triggered_by`` is ``None`` for a deployment Vercel made
    without GrokPot (a git push, the dashboard).
    """
    created = row.created_at
    ready = row.ready_at
    duration = round((ready - created).total_seconds(), 1) if created and ready else None
    triggered = (
        {"agent_id": row.agent_id, "agent_name": agent_name or "", "task_id": row.task_id}
        if row.agent_id
        else None
    )
    return {
        "id": row.id,
        "project_id": row.project_id,
        "vercel_id": row.vercel_id or "",
        "url": row.url or "",
        "inspector_url": row.inspector_url or "",
        "state": row.state or "QUEUED",
        "target": row.target or "preview",
        "source": row.source or "files",
        "ref": row.ref or "",
        "sha": row.sha or "",
        "triggered_by": triggered,
        "error": row.error or "",
        "created_at": _iso(created),
        "ready_at": _iso(ready),
        "duration_seconds": duration,
    }
