"""Deterministic provider used by the tests and for offline demos.

It reads the conversation so far (which tools have already returned) and emits the
next step, so it can drive a full multi-turn planning run without a network call.

The scripted behaviours, all keyed off the **system** prompt:

``run shell `cmd```, ``use skill `slug```, ``delegate to Name``
    Call that tool once, then report its output.
``write file `path` `content``` (v3.7 §29)
    Write that file in the workspace with ``write_file``, then finish — so a task can
    make a real change for the checkpoint/rollback tests.
``operate `action` `{params}```
    Call ``operate_agentdesk`` with that action, then finish with its output.
``create workflow `{...}``` (v3.6 §27.2)
    Call ``create_workflow`` with that JSON payload, then finish with its output.
``fail account `id``` (v3.3 §24)
    Raise a 429-style :class:`ProviderError` on that account, so failover is testable.
"workflow branch" (v3.6 §27.2)
    The branch judge: answers ``yes`` when the ``Question:`` line contains the word
    "yes", otherwise ``no``.
"workflow step" (v3.6 §27.2)
    A workflow's worker: replies ``Step done: <title>`` from the instructions' first
    ``Workflow step:`` line.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from ..runtime.prompts import worker_system_prompt
from .base import LLMProvider, LLMReply, ProviderError, ToolCall, flatten_text, is_part_list, parts_of

#: Marker every canned image description starts with, so ``view_image`` is testable
#: offline (``mock`` is listed as vision-capable in the catalog).
MOCK_VISION_PREFIX = "[mock vision]"

#: v3.3 §24: "fail account `work`" in a system prompt makes the mock raise a 429-style
#: :class:`ProviderError` whenever it is called through that account, so provider
#: failover is testable without a network. Repeat it to fail several accounts.
_FAIL_ACCOUNT_RE = re.compile(r"fail account `(?P<account>[a-z0-9-]{1,32})`", re.IGNORECASE)

# "delegate to <Name>" — a single-token agent name, as the mock's scripts use.
_DELEGATE_RE = re.compile(r"delegate to [\"']?([A-Za-z][\w-]*)", re.IGNORECASE)
_PROJECT_NAME_RE = re.compile(
    r"(?:project|projects)\s+(?:called|named)\s+[\"']?(.+?)[\"']?\s*(?:\.|,|$|\n|Goal:)",
    re.IGNORECASE,
)
_GOAL_RE = re.compile(r"goal:\s*(.+)", re.IGNORECASE | re.DOTALL)
# "run shell `echo hi`" in a system prompt — used by the approval-gate tests.
_SHELL_RE = re.compile(r"run shell `(?P<command>[^`]+)`", re.IGNORECASE)
# "use skill `web-research`" in a system prompt — used by the skills tests.
_USE_SKILL_RE = re.compile(r"use skill `(?P<skill>[^`]+)`", re.IGNORECASE)
# v3.7 §29: "write file `notes.md` `hello`" in a system prompt makes the agent really
# change its workspace, which is what the checkpoint tests need to snapshot.
_WRITE_FILE_RE = re.compile(r"write file `(?P<path>[^`]+)` `(?P<content>[^`]*)`", re.IGNORECASE)
# "operate `pause_agent` `{"agent_id": 3}`" in a system prompt — v3.1 §20, so the
# Administrator's control tool can be exercised end to end through a real task.
_OPERATE_RE = re.compile(
    r"operate `(?P<action>[^`]+)`(?:\s*`(?P<params>[^`]*)`)?", re.IGNORECASE | re.DOTALL
)
# v3.6 §27.2: "create workflow `{...}`" in a system prompt makes the Administrator call
# `create_workflow` with that JSON payload and then finish with the tool's output.
_CREATE_WORKFLOW_RE = re.compile(r"create workflow `(?P<payload>\{.*?\})`", re.IGNORECASE | re.DOTALL)
# v4.0: "call tool `vercel` `{"action": "deploy"}`" in a system prompt calls any tool the
# agent has with that JSON, then finishes with the tool's output — the generic marker
# the browser e2e uses for tools that have no marker of their own.
_CALL_TOOL_RE = re.compile(r"call tool `(?P<name>[A-Za-z0-9_.-]+)`(?:\s*`(?P<args>\{.*?\})`)?", re.IGNORECASE | re.DOTALL)
# The branch judge's question line, and a workflow step's first line.
_BRANCH_QUESTION_RE = re.compile(r"question:\s*(?P<question>.+)", re.IGNORECASE)
_STEP_TITLE_RE = re.compile(r"workflow step:\s*(?P<title>.+)", re.IGNORECASE)


class MockProvider(LLMProvider):
    name = "mock"

    def __init__(
        self,
        account: str = "default",
        api_key_getter: Callable[[], str] | None = None,
    ) -> None:
        """v3.3 §24: the mock carries its account so failover can be tested offline."""
        self.account = (account or "default").strip().lower() or "default"
        self._api_key_getter = api_key_getter or (lambda: f"mock-key-{self.account}")

    def api_key(self) -> str:
        """``mock-key-<account>`` — the account this instance is bound to, visibly."""
        return self._api_key_getter() or ""

    def configured(self) -> bool:
        return True

    async def chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        self._maybe_fail(system)
        reply = await self._chat(model, system, messages, tools)
        if not reply.usage:
            reply.usage = _mock_usage(system, messages, reply)
        return reply

    def _maybe_fail(self, system: str) -> None:
        """Raise the scripted rate-limit error when this account is marked as failing."""
        failing = {m.group("account").lower() for m in _FAIL_ACCOUNT_RE.finditer(system or "")}
        if self.account in failing:
            raise ProviderError(
                f"429 rate limit exceeded for account '{self.account}' (scripted mock failure)."
            )

    async def _chat(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMReply:
        images = _images(messages)
        if images:
            return LLMReply(text=_vision_reply(images, _first_user_text(messages)))

        tool_names = {t["name"] for t in (tools or [])}
        task_text = _first_user_text(messages)
        called = _tool_names_called(messages)

        # v3.6 §27.2: the two scripted workflow behaviours. The branch judge answers
        # "yes" when its question contains the word "yes" (and "no" otherwise), and any
        # agent whose system prompt mentions a workflow step reports the step as done.
        if "workflow branch" in system.lower():
            question = _BRANCH_QUESTION_RE.search(task_text)
            asked = (question.group("question") if question else task_text).lower()
            return LLMReply(text="yes" if "yes" in asked else "no")
        if "workflow step" in system.lower():
            title = _STEP_TITLE_RE.search(task_text)
            return LLMReply(
                text=f"Step done: {title.group('title').strip() if title else _short(task_text, 60)}"
            )

        if not tool_names:
            return LLMReply(text=_plain_reply(task_text))

        if "You are the Concierge" in system:
            return LLMReply(text=_plain_reply(task_text))

        # v3.1 §20: a scripted `operate_agentdesk` call, then finish with its output.
        operate = _OPERATE_RE.search(system)
        if operate and "operate_agentdesk" in tool_names:
            if "operate_agentdesk" not in called:
                return _call(
                    "mock-operate",
                    "operate_agentdesk",
                    {
                        "action": operate.group("action").strip(),
                        "params": _json_params(operate.group("params")),
                    },
                )
            output = _last_tool_output(messages, "operate_agentdesk")
            return _call(
                "mock-finish-operate",
                "finish",
                {"result": f"operate_agentdesk({operate.group('action').strip()}) -> {output}"},
            )

        # v4.0: a scripted call of any tool the agent has, then finish with its output.
        generic = _CALL_TOOL_RE.search(system)
        if generic and generic.group("name") in tool_names:
            name = generic.group("name")
            if name not in called:
                return _call(f"mock-call-{name}", name, _json_params(generic.group("args")))
            output = _last_tool_output(messages, name)
            if "finish" in tool_names:
                return _call("mock-finish-call", "finish", {"result": f"{name} -> {_short(output, 600)}"})
            return LLMReply(text=f"{name} -> {_short(output, 600)}")

        # v3.6 §27.4: a scripted `create_workflow` call, then finish with its output.
        pipeline = _CREATE_WORKFLOW_RE.search(system)
        if pipeline and "create_workflow" in tool_names:
            if "create_workflow" not in called:
                return _call("mock-create-workflow", "create_workflow", _json_params(pipeline.group("payload")))
            output = _last_tool_output(messages, "create_workflow")
            return _call("mock-finish-workflow", "finish", {"result": f"create_workflow -> {output}"})

        if "You are the Administrator" in system and "project" in task_text.lower():
            reply = self._administrator_step(task_text, messages, called, tool_names)
            if reply is not None:
                return reply
            return LLMReply(text=_admin_summary(task_text))

        skill = _USE_SKILL_RE.search(system)
        if skill and "use_skill" in tool_names:
            if "use_skill" not in called:
                return _call("mock-use-skill", "use_skill", {"name": skill.group("skill").strip()})
            loaded = _last_tool_output(messages, "use_skill")
            return _call(
                "mock-finish-skill",
                "finish",
                {"result": f"Loaded skill '{skill.group('skill').strip()}'.\n{_short(loaded, 400)}"},
            )

        write = _WRITE_FILE_RE.search(system)
        if write and "write_file" in tool_names:
            path = write.group("path").strip()
            if "write_file" not in called:
                return _call(
                    "mock-write-file",
                    "write_file",
                    {"path": path, "content": write.group("content")},
                )
            return _call(
                "mock-finish-write",
                "finish",
                {"result": f"Wrote {path}. {_last_tool_output(messages, 'write_file')}"},
            )

        shell = _SHELL_RE.search(system)
        if shell and "run_shell" in tool_names:
            if "run_shell" not in called:
                return _call("mock-run-shell", "run_shell", {"command": shell.group("command")})
            return LLMReply(text=f"Shell result: {_last_tool_output(messages, 'run_shell')}")

        match = _DELEGATE_RE.search(system)
        if match and "delegate_task" in tool_names and "delegate_task" not in called:
            target = match.group(1).strip().rstrip(".")
            return LLMReply(
                text="",
                tool_calls=[
                    ToolCall(
                        id="mock-delegate-1",
                        name="delegate_task",
                        arguments={
                            "agent_name": target,
                            "title": f"Help with: {_short(task_text)}",
                            "instructions": (
                                f"I was asked to: {task_text}\n"
                                "Please handle the part of this that you own and report back."
                            ),
                        },
                    )
                ],
            )

        return LLMReply(text=_plain_reply(task_text))

    # -- administrator scripted planning ---------------------------------- #

    def _administrator_step(
        self,
        task_text: str,
        messages: list[dict[str, Any]],
        called: list[str],
        tool_names: set[str],
    ) -> LLMReply | None:
        if "create_project" not in tool_names:
            return None

        name, goal = _parse_project_request(task_text)

        if "create_project" not in called:
            return _call("mock-create-project", "create_project", {"name": name, "goal": goal})

        project_id = _project_id_from_results(messages)
        plan = _plan_payload(name, goal)
        agents = plan["agents"]

        if "create_plan" not in called:
            return _call(
                "mock-create-plan",
                "create_plan",
                {
                    "project_id": project_id,
                    "markdown": _plan_markdown(plan),
                    "json": plan,
                },
            )

        made = called.count("create_agent")
        if made < len(agents):
            spec = agents[made]
            return _call(
                f"mock-create-agent-{made + 1}",
                "create_agent",
                {
                    "project_id": project_id,
                    "name": spec["name"],
                    "role": spec["role"],
                    "system_prompt": worker_system_prompt(
                        name=spec["name"],
                        role=spec["role"],
                        project=name,
                        goal=goal,
                        responsibilities=spec["responsibilities"],
                    ),
                    "recommended_tier": spec["recommended_tier"],
                    "rationale": spec["rationale"],
                },
            )

        if "assign_task" not in called:
            spec = agents[0]
            return _call(
                "mock-assign-task",
                "assign_task",
                {
                    "agent_name": spec["name"],
                    "title": f"Phase 1: {spec['role']}",
                    "instructions": (
                        f"Start phase 1 of {name}. {spec['responsibilities'][0]} "
                        "Report back with what you produced."
                    ),
                },
            )
        return None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> LLMReply:
    return LLMReply(text="", tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


def _json_params(raw: str | None) -> dict[str, Any]:
    """The ``params`` half of an ``operate`` script, tolerating an empty backtick pair."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_user_text(messages: list[dict[str, Any]]) -> str:
    for message in messages:
        if message.get("role") == "user":
            return flatten_text(message.get("content"))
    return ""


def _images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every image content part in the conversation (v3 §10)."""
    out: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not is_part_list(content):
            continue
        out.extend(part for part in parts_of(content) if part.get("type") == "image")
    return out


def _vision_reply(images: list[dict[str, Any]], question: str) -> str:
    """A canned but informative description, so vision is testable without a network."""
    kinds = ", ".join(sorted({str(i.get("media_type") or "image/png") for i in images}))
    payload = sum(len(str(i.get("data") or "")) for i in images)
    plural = "s" if len(images) != 1 else ""
    asked = _short(question, 200) or "Describe this image in detail."
    return (
        f"{MOCK_VISION_PREFIX} I received {len(images)} image{plural} ({kinds}; "
        f"{payload} base64 chars). It is a small test image: a plain block of colour "
        f"with no readable text. Question asked: {asked}"
    )


def _tool_names_called(messages: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for message in messages:
        if message.get("role") == "tool" and message.get("name"):
            names.append(str(message["name"]))
    return names


def _last_tool_output(messages: list[dict[str, Any]], name: str) -> str:
    for message in reversed(messages):
        if message.get("role") == "tool" and message.get("name") == name:
            return str(message.get("content") or "")
    return ""


def _project_id_from_results(messages: list[dict[str, Any]]) -> int:
    for message in messages:
        if message.get("role") == "tool" and message.get("name") == "create_project":
            try:
                payload = json.loads(str(message.get("content") or "{}"))
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("project_id"):
                return int(payload["project_id"])
    return 0


def _parse_project_request(text: str) -> tuple[str, str]:
    name_match = _PROJECT_NAME_RE.search(text)
    name = name_match.group(1).strip() if name_match else ""
    if not name:
        name = _short(text, 60) or "New Project"
    goal_match = _GOAL_RE.search(text)
    goal = goal_match.group(1).strip() if goal_match else text.strip()
    return name, goal


def _short(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _plain_reply(task_text: str) -> str:
    if not task_text:
        return "Ready when you are."
    return f"Done. {_short(task_text, 160)}"


def _plan_payload(name: str, goal: str) -> dict[str, Any]:
    return {
        "name": name,
        "goal": goal,
        "summary": (
            f"Deliver {name} in three phases: research and scope, build, then review "
            "and hand-off. Two agents with non-overlapping ownership."
        ),
        "phases": [
            {
                "name": "Phase 1 — Research & scope",
                "deliverables": [
                    "Landscape notes with sources",
                    "Scope document listing what is in and out",
                ],
                "owner": "Researcher",
            },
            {
                "name": "Phase 2 — Build",
                "deliverables": ["Working first version in the project workspace"],
                "owner": "Builder",
            },
            {
                "name": "Phase 3 — Review & hand-off",
                "deliverables": ["Review notes", "Hand-off summary for the user"],
                "owner": "Researcher",
            },
        ],
        "agents": [
            {
                "name": "Researcher",
                "role": "Research and scoping",
                "responsibilities": [
                    "Gather and cite the facts the project depends on.",
                    "Keep the scope document current.",
                ],
                "recommended_tier": "standard",
                "rationale": "Straightforward research and writing — standard is the best cost/quality fit.",
                "tools": ["web_search", "web_fetch", "write_file"],
            },
            {
                "name": "Builder",
                "role": "Implementation",
                "responsibilities": [
                    "Build the deliverables in the project workspace.",
                    "Keep the workspace organised and runnable.",
                ],
                "recommended_tier": "frontier",
                "rationale": "Owns architecture decisions and multi-step debugging, which needs the strongest reasoning.",
                "tools": ["write_file", "read_file", "run_shell"],
            },
        ],
        "risks": [
            "Scope creep if the goal is not pinned down in phase 1.",
            "Research and build can drift apart without a shared scope document.",
        ],
    }


def _plan_markdown(plan: dict[str, Any]) -> str:
    lines = [f"# {plan['name']} — Plan v1", "", "## Summary", plan["summary"], "", "## Phases"]
    for phase in plan["phases"]:
        lines.append(f"### {phase['name']} (owner: {phase['owner']})")
        lines.extend(f"- {item}" for item in phase["deliverables"])
        lines.append("")
    lines.append("## Agents")
    lines.append("| Agent | Role | Tier | Why |")
    lines.append("|---|---|---|---|")
    for agent in plan["agents"]:
        lines.append(
            f"| {agent['name']} | {agent['role']} | {agent['recommended_tier']} | {agent['rationale']} |"
        )
    lines.extend(["", "## Risks"])
    lines.extend(f"- {risk}" for risk in plan["risks"])
    return "\n".join(lines)


def _admin_summary(task_text: str) -> str:
    name, _ = _parse_project_request(task_text)
    return (
        f"{name} is set up. I wrote plan v1 (three phases) and created two agents: "
        "Researcher on the standard tier for the scoping work, and Builder on the "
        "frontier tier because it owns the architecture. Researcher has started "
        "phase 1."
    )


def _mock_usage(system: str, messages: list[dict[str, Any]], reply: LLMReply) -> dict[str, int]:
    """Deterministic token counts (~4 chars/token) so usage tracking is testable offline."""
    prompt_chars = len(system) + sum(len(flatten_text(m.get("content"))) for m in messages)
    output_chars = len(reply.text) + sum(len(str(call.arguments)) for call in reply.tool_calls)
    return {
        "input_tokens": max(1, prompt_chars // 4),
        "output_tokens": max(1, output_chars // 4),
    }
