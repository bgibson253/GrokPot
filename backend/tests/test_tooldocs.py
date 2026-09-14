"""Shipped tool docs (SPEC-v3 §22): one Markdown file per built-in, plug-in and control tool.

The point of this file is that the docs cannot silently drift from the code: a tool added
without a doc fails here, a doc naming a tool that no longer exists fails here, and a
parameters table that has stopped listing a real schema property fails here too.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk.runtime import tooldocs, tools, toolkit

# The 31 tools §22 asks for a doc apiece, plus `github` and `git` from v3.3 §25, the
# four workflow tools from v3.6 §27.4 and `vercel` from v4.0 §32.
# wait_for_tasks adds the dependency-graph collection tool; since then email_account,
# wallet_checkout, set_effort, media_info, cli_status, query_json and social_account.
# Cloudflare Pages adds its own deployment tool.
EXPECTED_COUNT = 48


@pytest.fixture(autouse=True)
def _app_loaded(client: TestClient) -> None:
    """Creating the app imports every router, so every plug-in has registered.

    Without it ``toolkit.entries()`` is missing memory, vision and browser — the modules
    are imported by their routers, not by ``tools.py``.
    """
    tooldocs.reset_cache()


def registry_names() -> set[str]:
    """Every tool that should have a doc: the built-in tables plus the plug-in registry."""
    return set(tools.builtin_kinds()) | set(toolkit.names())


# --------------------------------------------------------------------------- #
# The set of docs
# --------------------------------------------------------------------------- #


def test_every_tool_in_the_catalogue_and_the_registry_has_a_doc() -> None:
    documented = set(tooldocs.load())
    missing = sorted(registry_names() - documented)
    assert not missing, f"these tools have no agentdesk/tooldocs/<name>.md: {missing}"


def test_every_doc_names_a_tool_that_exists() -> None:
    orphans = sorted(set(tooldocs.load()) - registry_names())
    assert not orphans, f"these docs name tools that do not exist: {orphans}"


def test_there_are_the_thirty_one_docs_the_spec_asks_for() -> None:
    assert len(tooldocs.load()) == EXPECTED_COUNT
    assert len(registry_names()) == EXPECTED_COUNT


def test_the_doc_filename_matches_its_front_matter_name() -> None:
    for stem, doc in tooldocs.load().items():
        assert doc["name"] == stem, f"{stem}.md declares name: {doc['name']}"


# --------------------------------------------------------------------------- #
# Front-matter
# --------------------------------------------------------------------------- #


def test_every_doc_has_an_icon_a_title_and_a_real_group() -> None:
    for name, doc in tooldocs.load().items():
        emoji = doc["icon"].get("emoji") or ""
        assert emoji and not emoji.isascii(), f"{name}: icon must be an emoji, got {emoji!r}"
        assert doc["title"] and doc["title"][0].isupper(), f"{name}: title must be a display name"
        assert doc["group"] in toolkit.GROUPS, f"{name}: group '{doc['group']}' is not a workbench group"
        assert doc["group"] == tools.group_of(name), f"{name}: doc group disagrees with the catalogue"


def test_the_icons_are_distinct_so_the_tiles_can_be_told_apart() -> None:
    icons = [doc["icon"]["emoji"] for doc in tooldocs.load().values()]
    duplicates = sorted({icon for icon in icons if icons.count(icon) > 1})
    assert not duplicates, f"these icons are used by more than one tool: {duplicates}"


def test_every_group_has_a_fallback_icon() -> None:
    assert set(tooldocs.GROUP_ICONS) == set(toolkit.GROUPS)
    assert tooldocs.icon_for("no_such_tool", "memory") == "🧠"
    assert tooldocs.icon_for("no_such_tool", "nonsense") == tooldocs.FALLBACK_ICON
    assert tooldocs.icon_for("no_such_tool") == tooldocs.FALLBACK_ICON
    assert tooldocs.icon_for("run_shell") == "🖥️"
    assert tooldocs.icon_payload("no_such_tool", "mcp") == {"emoji": "🔌"}


def test_titles_fall_back_to_a_prettified_name() -> None:
    assert tooldocs.title_for("web_search") == "Web search"
    assert tooldocs.title_for("mcp__files__read_file") == "Mcp  files  read file"
    assert tooldocs.prettify("hn-search") == "Hn search"
    assert tooldocs.prettify("") == "Tool"
    assert tooldocs.doc_for("no_such_tool") is None
    assert tooldocs.markdown_for("no_such_tool") == ""


# --------------------------------------------------------------------------- #
# The bodies
# --------------------------------------------------------------------------- #


def test_every_doc_has_the_sections_the_spec_asks_for() -> None:
    for name, doc in tooldocs.load().items():
        body = doc["markdown"]
        assert body.startswith(f"# {doc['title']}"), f"{name}: the body starts with '# <title>'"
        for heading in ("## When to use it", "## Parameters", "## Example", "## Cautions"):
            assert heading in body, f"{name}: no '{heading}' section"
        # A paragraph on what it does, between the heading and the first section.
        intro = body.split("## When to use it")[0].split("\n", 1)[1].strip()
        assert len(intro) > 80, f"{name}: the intro paragraph is too thin to be useful"


def test_every_example_is_a_json_call_of_that_tool() -> None:
    import json

    for name, doc in tooldocs.load().items():
        block = doc["markdown"].split("## Example", 1)[1]
        match = re.search(r"```json\n(.*?)\n```", block, re.DOTALL)
        assert match is not None, f"{name}: the Example section has no ```json block"
        payload = json.loads(match.group(1))
        assert payload["tool"] == name, f"{name}: the example calls {payload['tool']}"
        assert isinstance(payload["arguments"], dict)


def test_every_parameters_table_mentions_every_schema_property() -> None:
    """A doc that has stopped listing a real parameter is out of date — fail."""
    schemas = {name: schema for name, (schema, _kinds) in tools.builtin_kinds().items()}
    for name, item in toolkit.entries():
        schemas[name] = item.schema

    for name, doc in tooldocs.load().items():
        section = doc["markdown"].split("## Parameters", 1)[1].split("## Example", 1)[0]
        properties = (schemas[name].get("parameters") or {}).get("properties") or {}
        if not properties:
            assert "Takes no parameters" in section, f"{name}: no parameters, so say so"
            continue
        assert "| Parameter | Type | Required |" in section, f"{name}: no parameters table"
        required = {str(p) for p in ((schemas[name].get("parameters") or {}).get("required") or [])}
        for param in properties:
            assert f"`{param}`" in section, f"{name}: the parameters table never mentions '{param}'"
            row = next(line for line in section.split("\n") if line.startswith(f"| `{param}` |"))
            cells = [cell.strip() for cell in row.strip("|").split("|")]
            assert cells[2] == ("yes" if param in required else "no"), f"{name}.{param}: wrong 'Required'"
            assert cells[3] and cells[3] != "—", f"{name}.{param}: the table says nothing about it"


def test_the_example_arguments_only_use_real_parameters() -> None:
    import json

    schemas = {name: schema for name, (schema, _kinds) in tools.builtin_kinds().items()}
    for name, item in toolkit.entries():
        schemas[name] = item.schema

    for name, doc in tooldocs.load().items():
        block = doc["markdown"].split("## Example", 1)[1]
        arguments = json.loads(re.search(r"```json\n(.*?)\n```", block, re.DOTALL).group(1))["arguments"]
        properties = set((schemas[name].get("parameters") or {}).get("properties") or {})
        unknown = sorted(set(arguments) - properties)
        assert not unknown, f"{name}: the example passes parameters that do not exist: {unknown}"
        required = set((schemas[name].get("parameters") or {}).get("required") or [])
        assert required <= set(arguments), f"{name}: the example omits required {sorted(required - set(arguments))}"


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def test_docs_are_read_once_and_can_be_refreshed(monkeypatch: pytest.MonkeyPatch) -> None:
    first = tooldocs.load()
    assert tooldocs.load() is first, "load() caches"

    reads: list[Path] = []
    real = Path.read_text

    def counting(self: Path, *args: Any, **kwargs: Any) -> str:
        reads.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    tooldocs.load()
    assert reads == [], "a cached load() touches no files"
    tooldocs.load(refresh=True)
    assert len(reads) == EXPECTED_COUNT


def test_a_missing_docs_folder_is_not_fatal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tooldocs, "DOCS_DIR", tmp_path / "nowhere")
    tooldocs.reset_cache()
    assert tooldocs.load() == {}
    assert tooldocs.title_for("run_shell") == "Run shell"  # still prettified
    assert tooldocs.icon_for("run_shell", "shell") == "🖥️"  # still the group's icon
    tooldocs.reset_cache()


def test_the_catalogue_carries_the_title_icon_and_doc_of_every_entry(client: TestClient) -> None:
    for entry in client.get("/api/tools").json()["builtin"]:
        assert entry["title"], f"{entry['name']} has no title"
        assert entry["icon"].get("emoji"), f"{entry['name']} has no icon"
        assert entry["doc"].startswith(f"# {entry['title']}"), f"{entry['name']} has no doc body"
