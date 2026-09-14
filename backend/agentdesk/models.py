"""SQLAlchemy ORM models."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    """ISO-8601 for an API timestamp, always with a UTC offset.

    Rows are stored as naive UTC (see :func:`utcnow`); serialising them bare
    (``2026-09-12T13:22:00``) makes browsers read them as *local* time, so the
    chat showed UTC clock times. Naive values are marked ``+00:00``; aware ones
    are converted to UTC first.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    max_parallel_agents: Mapped[int] = mapped_column(Integer, default=4)
    name: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="planning")  # planning|active|paused|done
    workspace_path: Mapped[str] = mapped_column(Text, default="")
    #: v3 budgets: month-to-date spend cap in USD. ``None`` means "no cap".
    budget_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: v3.3 §25 GitHub: the linked repository (``https://github.com/owner/name`` or
    #: anything else git can clone), the branch it is checked out on, the absolute path
    #: of the clone (default ``<workspace>/repo``) and the cached status dict
    #: ``{cloned, branch, ahead, behind, dirty, last_commit, checked_at}``.
    #: ``db._migrate`` adds all four to databases created before v3.3.
    repo_url: Mapped[str] = mapped_column(Text, default="")
    repo_branch: Mapped[str] = mapped_column(String(200), default="")
    repo_path: Mapped[str] = mapped_column(Text, default="")
    repo_status_json: Mapped[str] = mapped_column(Text, default="{}")
    #: v3.7 §28: a *general* project (the catch-all bucket, or one the user marked so)
    #: has no Project Lead; otherwise an implementation agent can also lead, and
    #: ``lead_agent_id`` points at that agent. Both are added to older databases by ``db._migrate``.
    is_general: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    lead_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: v4.0 §32 Vercel: the linked Vercel project (id + name), its production URL and the
    #: folder that is deployed when the project has no git link ("" = auto). All four
    #: are added to older databases by ``db._migrate``.
    cloudflare_project_name: Mapped[str] = mapped_column(Text, default="", server_default="")
    cloudflare_account_id: Mapped[str] = mapped_column(Text, default="", server_default="")
    cloudflare_deploy_root: Mapped[str] = mapped_column(Text, default="", server_default="")
    cloudflare_url: Mapped[str] = mapped_column(Text, default="", server_default="")
    vercel_project_id: Mapped[str] = mapped_column(String(100), default="", server_default="")
    vercel_project_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    vercel_url: Mapped[str] = mapped_column(Text, default="", server_default="")
    vercel_deploy_root: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Deployment(Base):
    """v4.0 §32: one Vercel deployment started from (or seen by) GrokPot."""

    __tablename__ = "deployments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    vercel_id: Mapped[str] = mapped_column(String(100), default="", index=True)
    url: Mapped[str] = mapped_column(Text, default="")
    inspector_url: Mapped[str] = mapped_column(Text, default="")
    #: QUEUED | INITIALIZING | BUILDING | READY | ERROR | CANCELED
    state: Mapped[str] = mapped_column(String(20), default="QUEUED")
    #: production | preview
    target: Mapped[str] = mapped_column(String(20), default="preview")
    #: git | files
    source: Mapped[str] = mapped_column(String(20), default="files")
    ref: Mapped[str] = mapped_column(String(200), default="")
    sha: Mapped[str] = mapped_column(String(60), default="")
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    markdown: Mapped[str] = mapped_column(Text, default="")
    json_text: Mapped[str] = mapped_column("json", Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    parent_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # concierge|administrator|lead|worker (``lead`` = v3.7 §28, the project's coordinator)
    kind: Mapped[str] = mapped_column(String(20), default="worker")
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(Text, default="")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="default")
    #: v5.1: reasoning effort — "" (the model's default), low, medium, high, xhigh, max.
    #: Each provider maps it to its own dial (see ``providers/effort.py``).
    effort: Mapped[str] = mapped_column(String(20), default="")
    recommended_tier: Mapped[str] = mapped_column(String(20), default="standard")
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="red")  # green|yellow|red
    status_detail: Mapped[str] = mapped_column(Text, default="")
    waiting_on_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_task_budget_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    per_task_budget_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: JSON list of skill slugs explicitly attached to this agent (v2.1).
    #: ``db._migrate`` adds this column to databases created before v2.1.
    skills_json: Mapped[str] = mapped_column(Text, default="[]")
    #: v3 control: a paused agent keeps its queue but the orchestrator does not start it.
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    #: True when the pause came from pausing the whole project, so resuming the project
    #: only wakes the agents it actually put to sleep.
    paused_by_project: Mapped[bool] = mapped_column(Boolean, default=False)
    #: v3.1 tools: JSON list of built-in/plug-in tool names this agent must not get.
    disabled_tools_json: Mapped[str] = mapped_column(Text, default="[]")
    #: v3.1 tools: JSON list of :class:`CustomTool` slugs attached to this agent.
    custom_tools_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300), default="")
    instructions: Mapped[str] = mapped_column(Text, default="")
    origin_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|running|blocked|done|failed
    result: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source_cron_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    depends_on_json: Mapped[str] = mapped_column(Text, default="[]")
    blocked_on_json: Mapped[str] = mapped_column(Text, default="[]")
    parent_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    on_failure: Mapped[str] = mapped_column(String(20), default="fail")
    budget_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    budget_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resume: Mapped[bool] = mapped_column(Boolean, default=False)



class Trace(Base):
    """One line of an agent's transcript: what went in, what came out, every tool call."""

    __tablename__ = "traces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # task_start | user | assistant | tool_call | tool_result | final | error
    kind: Mapped[str] = mapped_column(String(20), default="assistant")
    content: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    from_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: chat|voice|sms|<messaging channel>|internal (agent-to-agent)|import (v4.1 §33: a
    #: session brought over from another tool).
    channel: Mapped[str] = mapped_column(String(20), default="chat")
    role: Mapped[str] = mapped_column(String(20), default="user")  # user|assistant|system|tool
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Usage(Base):
    """One row per LLM call (Stream A writes it; the usage endpoints read it)."""

    __tablename__ = "usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(60), default="")
    model: Mapped[str] = mapped_column(String(200), default="")
    #: v3.3 §24: which subscription of ``provider`` paid for this call ("default" = the
    #: legacy single key). Added by the automatic column migration in :mod:`agentdesk.db`.
    account: Mapped[str] = mapped_column(String(40), default="default")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    tier: Mapped[str] = mapped_column(String(20), default="")
    budget_remaining: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ChannelBinding(Base):
    """A messaging thread pinned to one agent (Stream B)."""

    __tablename__ = "channel_bindings"
    __table_args__ = (UniqueConstraint("channel_id", "thread_key", name="uq_binding_channel_thread"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(40), index=True)
    thread_key: Mapped[str] = mapped_column(String(300), index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Approval(Base):
    """A tool call waiting for the user's decision (Stream B)."""

    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    tool: Mapped[str] = mapped_column(String(120), default="")
    arguments_json: Mapped[str] = mapped_column(Text, default="{}")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|denied|expired
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_via: Mapped[str] = mapped_column(String(40), default="")


class Skill(Base):
    """A reusable instruction pack (v2.1).

    The folder on disk at :attr:`path` is the source of truth for the files; this
    row mirrors ``SKILL.md`` so listing and prompt-building need no disk I/O.
    """

    __tablename__ = "skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    version: Mapped[str] = mapped_column(String(40), default="1")
    source: Mapped[str] = mapped_column(String(20), default="local")  # local|import|folder
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    path: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    scope: Mapped[str] = mapped_column(String(20), default="assigned")  # all|assigned
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    #: v5.2 usage tracking: when an agent last loaded this skill (``use_skill`` or
    #: ``read_skill_file``) and how many times. ``None`` = no load observed since tracking
    #: began (``AppMeta`` ``usage_tracking_since``); it is *not* "never used" for a skill
    #: older than that. Both are added to older databases by ``db._migrate``.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, default=0)


class ToolUsage(Base):
    """One use counter per (agent, thing) — what the stale-candidate query reads (v5.2).

    ``kind`` is ``tool`` (any name the agent called through ``tools.execute``: built-in,
    plug-in, custom-tool slug or ``mcp__<server>__<tool>``), ``skill`` (a slug the agent
    loaded) or ``mcp_server`` (a server id, rolled up over every agent). ``agent_id`` 0
    is the roll-up row that belongs to no single agent; an agent's rows are purged with
    it. ``tracked_since`` is when the row was first seen (first use, or the server's
    first sight in ``McpManager.sync``) — the floor for "idle since" when there is no use.
    """

    __tablename__ = "tool_usage"
    __table_args__ = (UniqueConstraint("agent_id", "kind", "name", name="uq_tool_usage_agent_kind_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    tracked_since: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AppMeta(Base):
    """Small facts about this database itself (v5.2).

    ``usage_tracking_since`` — the moment the usage columns first existed *here*
    (written once by ``db.init``). The stale-candidate query treats anything created
    before it as "tracked since then", so an upgrade never makes a long-lived skill or
    tool look deletable merely because nobody was counting before.
    """

    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Memory(Base):
    """A durable fact, preference or lesson (v3 §1).

    ``scope`` is ``global``, ``agent:<id>`` or ``project:<id>``. ``key`` is a short
    label that is unique inside a scope when it is set — :func:`store.upsert_memory`
    enforces that, rather than a table constraint, so an empty key stays legal and an
    upgraded database needs no new index.

    The ``tags`` column is spelled ``tags_json`` in Python (it holds a JSON list) but
    keeps its plain name in SQLite so ``memory_fts`` can be an external-content FTS5
    table over it — FTS5 selects its own column names straight from the base table.
    """

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(80), default="global", index=True)
    key: Mapped[str] = mapped_column(String(120), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    tags_json: Mapped[str] = mapped_column("tags", Text, default="[]")
    source: Mapped[str] = mapped_column(String(120), default="user")  # user | agent name
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SkillProposal(Base):
    """A skill an agent wants to add, waiting for the user's review (v3 §2)."""

    __tablename__ = "skill_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), default="", index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    proposed_by_agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending|accepted|rejected
    #: Set when the proposal updates an existing skill rather than adding one.
    existing_slug: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CustomTool(Base):
    """A tool the user (or the Administrator) defined: an HTTP call or a script (v3.1 §19).

    The folder ``<data_dir>/tools/<slug>/`` holds ``TOOL.md`` — YAML front-matter with
    the same record minus its ids, then a markdown body — so tools can be written by
    hand and rescanned (v3.2 §22). Enabled rows are registered with
    :mod:`agentdesk.runtime.toolkit` at startup and after every mutation, which is how
    an agent gets to call one.
    """

    __tablename__ = "custom_tools"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    #: v3.2 §22: display name for the tile. Defaults to a prettified slug.
    title: Mapped[str] = mapped_column(String(200), default="")
    #: v3.2 §22: an emoji, or the filename of an image in the tool's folder.
    icon: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    #: v3.2 §22: the markdown body of ``TOOL.md`` — what people read in the app.
    body: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(20), default="http")  # http|script
    #: JSON-schema object: ``{type:"object", properties:{…}, required:[…]}``.
    parameters_json: Mapped[str] = mapped_column(Text, default="{}")
    #: The HTTP request or the script invocation — see :mod:`agentdesk.runtime.custom_tools`.
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    scope: Mapped[str] = mapped_column(String(20), default="assigned")  # all|assigned
    #: JSON list of agent kinds that may call it.
    kinds_json: Mapped[str] = mapped_column(Text, default='["worker", "lead", "administrator"]')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=60)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, default=0)


class CronJob(Base):
    __tablename__ = "cron_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    cron_expr: Mapped[str] = mapped_column(String(120))
    human_freq: Mapped[str] = mapped_column(String(120), default="")
    instructions: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: v3.6 §27.3: a schedule the Administrator asked for waits for the user. Default
    #: **true** so every row written before v3.6 stays valid (and keeps firing);
    #: ``schedule_cron`` creates its jobs ``approved=False, enabled=False`` and the
    #: approval's decision handler turns both on. The ``server_default`` matters: it is
    #: what ``db._migrate`` writes into an upgraded database, so a freshly created table
    #: has to accept an INSERT that predates the column too.
    approved: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("1"))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# --------------------------------------------------------------------------- #
# v3.6 §27: workflows
# --------------------------------------------------------------------------- #


class Workflow(Base):
    """A graph of steps the project's agents run (v3.6 §27.1).

    ``graph_json`` holds ``{"nodes": [...], "edges": [...]}`` and ``trigger_json`` one of
    ``{"type": "manual"}``, ``{"type": "schedule", "cron_expr", "human_freq"}`` or
    ``{"type": "event", "source", "filter"}`` — see :mod:`agentdesk.runtime.workflows`,
    which validates both before they are written.
    """

    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    trigger_json: Mapped[str] = mapped_column(Text, default='{"type": "manual"}')
    graph_json: Mapped[str] = mapped_column(Text, default='{"nodes": [], "edges": []}')
    status: Mapped[str] = mapped_column(String(20), default="active")  # active|paused|draft
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[str] = mapped_column(String(20), default="user")  # administrator|user
    #: v3.6 §27.3: a schedule the Administrator proposed only fires once the user says yes.
    schedule_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkflowRun(Base):
    """One execution of a :class:`Workflow` (v3.6 §27.1).

    ``state_json`` is ``{"nodes": {id: {...}}, "outputs": {id: str}, "current": [ids]}`` —
    the whole run overlay the UI draws, rewritten on every node transition.
    """

    __tablename__ = "workflow_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # queued|running|waiting|done|failed|cancelled
    status: Mapped[str] = mapped_column(String(20), default="queued")
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual|schedule|event|administrator
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    error: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# --------------------------------------------------------------------------- #
# v3.7 §29: rollback
# --------------------------------------------------------------------------- #


class Checkpoint(Base):
    """One snapshot of a project's workspace (v3.7 §29).

    The bytes live in the project's history repository
    (``<data_dir>/history/project-<id>.git``); this row is the index over it:
    ``commit_sha`` is the workspace snapshot and ``repo_head``/``repo_stash``/
    ``repo_branch`` capture the project's ``repo/`` clone separately (a stash *object*,
    so a dirty working copy can be restored without touching its history).

    Two checkpoints in a row with an identical tree share one ``commit_sha`` — the row is
    still written, so "before/after this task" always has both ends.
    """

    __tablename__ = "checkpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    #: before|after|manual|pre-rollback
    phase: Mapped[str] = mapped_column(String(20), default="manual")
    label: Mapped[str] = mapped_column(Text, default="")
    commit_sha: Mapped[str] = mapped_column(String(60), default="")
    repo_head: Mapped[str | None] = mapped_column(String(60), nullable=True)
    repo_stash: Mapped[str | None] = mapped_column(String(60), nullable=True)
    repo_branch: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: How many files differ from the previous checkpoint of this project.
    files_changed: Mapped[int] = mapped_column(Integer, default=0)
    #: Short human summary of that difference, e.g. ``"+3 −1 ~2 files"``.
    summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class TaskStep(Base):
    """Append-only neutral task journal; sequences are allocated by the writer."""
    __tablename__ = "task_steps"
    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_task_step"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DurableEvent(Base):
    __tablename__ = "durable_events"
    __table_args__ = {"sqlite_autoincrement": True}
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    cost_usd: Mapped[float] = mapped_column(Float)
    tokens: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
