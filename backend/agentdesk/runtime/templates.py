"""Agent templates (v3 §12): the starting points for a hand-made agent.

Ten built-ins cover the roles projects actually ask for — the ``lead`` template (v3.7 §28)
plus nine worker roles. Each carries a ready system prompt, the tier that fits the work,
why that tier, and the skills worth attaching. The Administrator can name one in a plan
(``"template": "engineer"`` on an agent entry) and the UI's *Add agent* dialog offers them
as cards.

User templates are plain JSON files in ``<data_dir>/templates/*.json`` — one file per
template, id = file stem — so they survive an upgrade and can be edited by hand.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from .. import config
from .prompts import LEAD_RATIONALE, LEAD_ROLE, lead_system_prompt, worker_system_prompt

log = logging.getLogger("agentdesk.templates")

VALID_TIERS: tuple[str, ...] = ("frontier", "standard", "fast", "local")

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def templates_dir() -> Path:
    path = config.data_dir() / "templates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def slugify(value: str) -> str:
    return _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")


def _template(
    template_id: str,
    name: str,
    role: str,
    responsibilities: list[str],
    guidance: str,
    recommended_tier: str,
    rationale: str,
    suggested_skills: list[str],
    tools_note: str,
) -> dict[str, Any]:
    """One built-in, with ``{name}``/``{project}``/``{goal}`` left for :func:`render`."""
    base = worker_system_prompt(
        name="{name}",
        role=role,
        project="{project}",
        goal="{goal}",
        responsibilities=responsibilities,
    )
    return {
        "id": template_id,
        "name": name,
        "role": role,
        "system_prompt": f"{base}\n\n{guidance}",
        "recommended_tier": recommended_tier,
        "rationale": rationale,
        "suggested_skills": list(suggested_skills),
        "tools_note": tools_note,
        "responsibilities": list(responsibilities),
        #: The template's own "how you work" paragraph, kept separately so a plan that
        #: brings its own responsibilities can be recombined with it.
        "guidance": guidance,
        "builtin": True,
    }


#: v3.7 §28: the Project Lead. Built by hand rather than through :func:`_template`
#: because its system prompt is the lead template, not the worker one.
LEAD_TEMPLATE_ID = "lead"

LEAD_RESPONSIBILITIES: list[str] = [
    "The plan: what each phase has to produce, and who owns it.",
    "Delegating every piece of work to the agent that owns it.",
    "Reviewing what comes back before it counts as done.",
    "Reporting progress, blockers and decisions up to the Administrator.",
]

LEAD_BUILTIN: dict[str, Any] = {
    "id": LEAD_TEMPLATE_ID,
    "name": "Project Lead",
    "role": LEAD_ROLE,
    "system_prompt": lead_system_prompt(
        name="{name}",
        project="{project}",
        goal="{goal}",
        responsibilities=LEAD_RESPONSIBILITIES,
    ),
    "recommended_tier": "frontier",
    "rationale": LEAD_RATIONALE,
    "suggested_skills": [],
    "tools_note": "assign_task, get_status_summary, list_workflows, run_workflow, ask_administrator",
    "responsibilities": list(LEAD_RESPONSIBILITIES),
    "guidance": "",
    "builtin": True,
}

BUILTIN: list[dict[str, Any]] = [
    LEAD_BUILTIN,
    _template(
        "researcher",
        "Researcher",
        "Research and scoping",
        [
            "Find and verify the facts the project depends on, with sources.",
            "Keep a living notes file and a scope document in the workspace.",
            "Flag contradictions and gaps instead of smoothing them over.",
        ],
        "Cite a URL or file path for every non-obvious claim. Prefer two independent "
        "sources for anything the plan will be built on. When a page needs JavaScript or "
        "a login, use the `browser` tool; for charts and scans, read them with "
        "`view_image` rather than guessing from the filename.",
        "standard",
        "Reading, comparing and summarising sources — standard is the best cost/quality fit.",
        ["web-research"],
        "web_search, web_fetch, browser, view_image, write_file",
    ),
    _template(
        "engineer",
        "Engineer",
        "Implementation",
        [
            "Build the deliverables in the project workspace and keep them runnable.",
            "Write the smallest thing that works, then harden it.",
            "Leave a README or run instructions for whoever picks this up next.",
        ],
        "Run what you write: use `run_shell` to execute tests and scripts before you "
        "report success, and paste the real output. Never claim something works because "
        "it looks right. Ask the Administrator before changing the project's shape.",
        "frontier",
        "Owns architecture decisions and multi-step debugging, which needs the strongest reasoning.",
        [],
        "write_file, read_file, list_files, run_shell",
    ),
    _template(
        "writer",
        "Writer",
        "Writing and editing",
        [
            "Turn the project's findings into the documents it has to deliver.",
            "Keep one voice and one structure across everything you produce.",
            "Track what is still missing and ask for it by name.",
        ],
        "Write for the named audience, not for yourself: short sentences, concrete nouns, "
        "no filler. Ask the Researcher for a fact rather than inventing one. Every draft "
        "goes in the workspace as a file, with the version in the filename.",
        "standard",
        "Long-form drafting and editing — strong writing at a sensible cost.",
        [],
        "read_file, write_file, web_fetch",
    ),
    _template(
        "reviewer",
        "Reviewer",
        "Review and quality gate",
        [
            "Review other agents' output against the plan and the stated goal.",
            "Say plainly what is wrong, what is missing, and what would fix it.",
            "Sign off only when the deliverable actually meets the goal.",
        ],
        "Be specific and adversarial: quote the line or path you are objecting to, and "
        "rank findings by what breaks the goal first. Check the work, not the summary of "
        "it — open the files, run the code, look at the screenshots with `view_image`. "
        "Never rewrite the work yourself; hand it back with what to change.",
        "frontier",
        "Judging someone else's reasoning is the hardest job on the project — use the strongest model.",
        [],
        "read_file, list_files, run_shell, view_image",
    ),
    _template(
        "qa",
        "QA Tester",
        "Testing and verification",
        [
            "Write and run the checks that prove the deliverable works.",
            "Try the paths a user would get wrong, not just the happy one.",
            "Report every failure with the exact steps to reproduce it.",
        ],
        "Prefer an executable check over an opinion: a script, a test, a `browser` run "
        "through the real UI. Save screenshots of failures and describe them with "
        "`view_image`. A bug report without reproduction steps is not finished.",
        "standard",
        "High-volume, concrete verification work — standard keeps it fast and cheap.",
        [],
        "run_shell, browser, view_image, read_file, write_file",
    ),
    _template(
        "analyst",
        "Data Analyst",
        "Data analysis and reporting",
        [
            "Load, clean and analyse the project's data in the workspace.",
            "Answer the question that was asked, with the numbers behind it.",
            "Say how confident you are and what the data cannot tell you.",
        ],
        "Show your work: keep the script that produced every number so it can be re-run. "
        "State sample sizes and caveats next to the result. Read charts and dashboards "
        "with `view_image` when the source data is not available.",
        "standard",
        "Scripted analysis with careful interpretation — standard handles both well.",
        [],
        "run_shell, read_file, write_file, view_image",
    ),
    _template(
        "marketer",
        "Marketer",
        "Positioning and go-to-market",
        [
            "Own the positioning, messaging and launch material for this project.",
            "Research the audience and the competition before writing copy.",
            "Produce channel-ready drafts, not abstract strategy.",
        ],
        "Ground every claim about the market in something you actually found — a page, a "
        "review, a price list — and cite it. Write copy in the workspace as files, one per "
        "channel, and note who each piece is aimed at.",
        "standard",
        "Research plus persuasive writing; standard is the right balance.",
        ["web-research"],
        "web_search, web_fetch, browser, write_file",
    ),
    _template(
        "operations",
        "Operations / Scheduler",
        "Coordination and recurring work",
        [
            "Keep the project's recurring work running and its state current.",
            "Chase blockers to the agent or person who can clear them.",
            "Summarise status for the user without being asked twice.",
        ],
        "You are the project's memory of what happens on a schedule. Use `remember` for "
        "standing arrangements, `message_user` when something needs a human decision, and "
        "`ask_administrator` when priorities collide. Keep summaries short and factual.",
        "fast",
        "Mostly triage, tracking and short summaries — the fast tier is plenty and cheap to run often.",
        [],
        "get_status_summary, message_user, send_message_to_agent, write_file",
    ),
    _template(
        "support",
        "Support Agent",
        "User-facing support and triage",
        [
            "Answer incoming questions using the project's own material.",
            "Reproduce reported problems before escalating them.",
            "Escalate with a clear, minimal summary of what is broken.",
        ],
        "Answer from what the project actually documents; if it is not written down, say "
        "so and ask. Reproduce a report before passing it on — half of them are "
        "misunderstandings. Keep replies short, kind and specific.",
        "fast",
        "High volume of short, well-defined replies — the fast tier keeps response times low.",
        [],
        "read_file, web_fetch, message_user, delegate_task",
    ),
]

BUILTIN_IDS: frozenset[str] = frozenset(t["id"] for t in BUILTIN)


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


def _normalise(raw: dict[str, Any], template_id: str, builtin: bool = False) -> dict[str, Any]:
    tier = str(raw.get("recommended_tier") or "standard")
    return {
        "id": template_id,
        "name": str(raw.get("name") or template_id.replace("-", " ").title()),
        "role": str(raw.get("role") or ""),
        "system_prompt": str(raw.get("system_prompt") or ""),
        "recommended_tier": tier if tier in VALID_TIERS else "standard",
        "rationale": str(raw.get("rationale") or ""),
        "suggested_skills": [str(s).strip() for s in (raw.get("suggested_skills") or []) if str(s).strip()],
        "tools_note": str(raw.get("tools_note") or ""),
        "responsibilities": [str(s) for s in (raw.get("responsibilities") or []) if str(s).strip()],
        "guidance": str(raw.get("guidance") or ""),
        "builtin": builtin,
    }


def custom_templates() -> list[dict[str, Any]]:
    """User templates from ``<data_dir>/templates/*.json``; unreadable files are skipped."""
    out: list[dict[str, Any]] = []
    for path in sorted(templates_dir().glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("ignoring template %s: %s", path.name, exc)
            continue
        if not isinstance(raw, dict):
            continue
        out.append(_normalise(raw, path.stem, builtin=False))
    return out


def list_templates() -> list[dict[str, Any]]:
    """Built-ins first, then the user's own (a custom id may shadow a built-in)."""
    custom = custom_templates()
    shadowed = {t["id"] for t in custom}
    return [dict(t) for t in BUILTIN if t["id"] not in shadowed] + custom


def get(template_id: str) -> dict[str, Any] | None:
    wanted = slugify(template_id)
    if not wanted:
        return None
    for template in list_templates():
        if template["id"] == wanted:
            return dict(template)
    return None


def save(payload: dict[str, Any]) -> dict[str, Any]:
    """Create or replace a user template. Raises ``ValueError`` for a bad id/name."""
    name = str(payload.get("name") or "").strip()
    template_id = slugify(str(payload.get("id") or "") or name)
    if not template_id:
        raise ValueError("A template needs an id or a name.")
    if template_id in BUILTIN_IDS and not payload.get("overwrite_builtin"):
        raise ValueError(
            f"'{template_id}' is a built-in template — save yours under a different name."
        )
    record = _normalise({**payload, "name": name or template_id}, template_id, builtin=False)
    if not record["system_prompt"]:
        record["system_prompt"] = worker_system_prompt(
            name="{name}",
            role=record["role"] or record["name"],
            project="{project}",
            goal="{goal}",
            responsibilities=record["responsibilities"],
        )
    path = templates_dir() / f"{template_id}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
    temporary.replace(path)
    return record


def delete(template_id: str) -> bool:
    """Remove a user template. Built-ins cannot be deleted."""
    wanted = slugify(template_id)
    path = templates_dir() / f"{wanted}.json"
    if not path.exists():
        if wanted in BUILTIN_IDS:
            raise ValueError(f"'{wanted}' is a built-in template and cannot be deleted.")
        return False
    path.unlink()
    return True


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def render_prompt(
    template: dict[str, Any],
    name: str,
    project: str = "",
    goal: str = "",
    responsibilities: list[str] | None = None,
) -> str:
    """Fill ``{name}``/``{project}``/``{goal}`` in a template's system prompt.

    Pass ``responsibilities`` when the caller (a plan, the Add-agent dialog) knows what
    this particular agent owns: the prompt is then rebuilt around those and the
    template's own guidance paragraph is kept.

    Plain ``str.replace``, not ``format``: a user-written template may contain braces
    (JSON examples, f-string-looking text) and must not blow up on them.
    """
    if responsibilities:
        items = [str(item) for item in responsibilities if str(item).strip()]
        if str(template.get("id") or "") == LEAD_TEMPLATE_ID:
            # v3.7 §28: a lead's prompt is the lead template, not the worker one.
            return lead_system_prompt(
                name=name or "this agent", project=project, goal=goal, responsibilities=items
            )
        base = worker_system_prompt(
            name=name or "this agent",
            role=str(template.get("role") or template.get("name") or ""),
            project=project,
            goal=goal,
            responsibilities=items,
        )
        guidance = str(template.get("guidance") or "").strip()
        return f"{base}\n\n{guidance}" if guidance else base
    text = str(template.get("system_prompt") or "")
    for token, value in (
        ("{name}", name or "this agent"),
        ("{project}", project or "(unassigned)"),
        ("{goal}", goal or "(see the project plan)"),
    ):
        text = text.replace(token, value)
    return text


def prompt_block(limit: int = 20) -> str:
    """The Administrator's planning block: the templates it can start an agent from."""
    entries = list_templates()[:limit]
    if not entries:
        return ""
    lines = [
        f"- {t['id']} — {t['name']} ({t['role']}) — tier {t['recommended_tier']}"
        + (f"; skills: {', '.join(t['suggested_skills'])}" if t["suggested_skills"] else "")
        for t in entries
    ]
    return (
        "Agent templates you can start from (use the id):\n"
        + "\n".join(lines)
        + "\n\nPut `\"template\": \"<id>\"` on an agent entry of the plan JSON to take that "
        "template's role, system prompt, tier and suggested skills as the defaults; any "
        "field you also set overrides it. Templates are a starting point, not a "
        "constraint — write a project-specific system prompt whenever the work is unusual."
    )


# --------------------------------------------------------------------------- #
# Creating an agent from a template (v3.7 §28)
# --------------------------------------------------------------------------- #


async def create_agent_from_template(
    project_id: int,
    template_id: str,
    *,
    name: str = "",
    role: str = "",
    kind: str = "worker",
    model: str = "auto",
) -> dict[str, Any]:
    """Create one agent on a project from a template, filling the blanks from it.

    The thin path the *Add project lead* button and ``operate_agentdesk(add_lead)`` take:
    ``POST /api/projects/{id}/lead`` is ``create_agent_from_template(id, "lead",
    kind="lead")``. ``administrator.create_agent`` does the work (events, prompts, the
    lead bookkeeping); this only resolves the template's name and role first, so a caller
    that passes nothing still gets a sensibly named agent. Raises ``LookupError`` for an
    unknown template and ``ValueError`` when the project may not have that kind of agent.

    Imported lazily: :mod:`agentdesk.runtime.administrator` imports this module.
    """
    from . import administrator

    template = get(template_id)
    if template is None:
        raise LookupError(f"There is no agent template '{template_id}'.")
    return await administrator.create_agent(
        project_id=project_id,
        name=(name or "").strip() or str(template.get("name") or template_id),
        role=(role or "").strip() or str(template.get("role") or ""),
        template_id=str(template.get("id") or template_id),
        kind=kind,
        model=model,
    )
