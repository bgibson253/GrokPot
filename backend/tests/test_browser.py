"""Browser automation (SPEC-v3 §11).

The unavailable path and the status endpoint are always exercised: those are what a
fresh install actually hits. A real Chromium run only happens when Playwright is
importable *and* ``AGENTDESK_TEST_BROWSER=1`` is set, so CI without browsers stays green.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from agentdesk import config, db, store
from agentdesk.runtime import browser, tools

REAL_BROWSER = bool(os.environ.get("AGENTDESK_TEST_BROWSER")) and browser.installed()
requires_browser = pytest.mark.skipif(
    not REAL_BROWSER,
    reason="set AGENTDESK_TEST_BROWSER=1 with playwright installed to run the real browser",
)


@pytest.fixture()
def surfer(data_dir: Path) -> dict[str, Any]:
    config.update_settings({"approval_mode": "off", "default_model": "mock:mock"})
    browser.forget_status()
    project = db.with_session(store.create_project, "Web", "Read the web")
    return db.with_session(store.create_agent, name="Surfer", project_id=project["id"])


@pytest.fixture()
def no_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend Playwright was never installed, whatever this machine has."""
    monkeypatch.setattr(browser, "installed", lambda: False)
    browser.forget_status()
    yield
    browser.forget_status()


# --------------------------------------------------------------------------- #
# Unavailable path
# --------------------------------------------------------------------------- #


async def test_status_reports_missing_playwright(no_playwright: None) -> None:
    state = await browser.status(force=True)
    assert state["available"] is False
    assert state["playwright_installed"] is False
    assert "not installed" in state["reason"]
    assert "playwright install chromium" in state["install_cmd"]


async def test_the_tool_explains_how_to_install(surfer: dict[str, Any], no_playwright: None) -> None:
    ctx = tools.ToolContext(agent=surfer, task_id=1)
    out = await tools.execute(ctx, "browser", {"action": "open", "url": "https://example.com"})
    assert out.startswith(browser.UNAVAILABLE_PREFIX)
    assert "pip install playwright" in out


async def test_status_endpoint_never_fails(client: Any, no_playwright: None) -> None:
    response = client.get("/api/browser/status")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert body["install_cmd"]
    assert body["installing"] is False


async def test_install_endpoint_reports_when_already_installed(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ready(force: bool = False) -> dict[str, Any]:
        return {"available": True, "reason": "", "install_cmd": browser.INSTALL_CMD}

    monkeypatch.setattr(browser, "status", ready)
    body = client.post("/api/browser/install").json()
    assert body["started"] is False
    assert "already installed" in body["reason"]


async def test_install_streams_progress_over_the_websocket(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install runs in a thread and every line is published as ``browser_install``."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        browser,
        "_publish_install",
        lambda status_name, line="": seen.append((status_name, line)),
    )
    monkeypatch.setattr(browser, "install_commands", lambda: [["true"]])
    monkeypatch.setattr(browser, "_stream", lambda command: (seen.append(("running", " ".join(command))), 0)[1])

    async def missing(force: bool = False) -> dict[str, Any]:
        return {"available": False, "reason": "not installed", "install_cmd": browser.INSTALL_CMD}

    monkeypatch.setattr(browser, "status", missing)

    started = await browser.install()
    assert started["started"] is True
    await browser._install_task  # noqa: SLF001 - the test waits for the background install

    statuses = [status for status, _ in seen]
    assert statuses[0] == "started"
    assert "running" in statuses
    assert statuses[-1] == "failed"  # `status` still reports unavailable, so it says so


async def test_install_reports_a_failing_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        browser, "_publish_install", lambda status_name, line="": seen.append((status_name, line))
    )
    monkeypatch.setattr(browser, "install_commands", lambda: [["false"]])
    assert browser._install_blocking() is False  # noqa: SLF001 - the unit under test
    assert seen[-1][0] == "failed"


# --------------------------------------------------------------------------- #
# Guards that do not need a browser
# --------------------------------------------------------------------------- #


async def test_unknown_actions_and_a_disabled_tool(surfer: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=surfer, task_id=1)
    assert "unknown action" in await browser.run(ctx, {"action": "fly"})

    config.update_settings({"browser_enabled": False})
    assert "browser" not in {t["name"] for t in tools.tools_for(surfer)}
    assert browser.UNAVAILABLE_PREFIX in await browser.run(ctx, {"action": "open", "url": "x"})
    config.update_settings({"browser_enabled": True})


def test_file_urls_may_not_leave_the_workspace(surfer: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=surfer, task_id=1)
    inside = ctx.workspace() / "page.html"
    inside.write_text("<html><body>hi</body></html>")

    assert browser._normalise_url(ctx, "example.com") == "https://example.com"  # noqa: SLF001
    assert browser._normalise_url(ctx, f"file://{inside}").endswith("page.html")  # noqa: SLF001
    with pytest.raises(ValueError, match="workspace"):
        browser._normalise_url(ctx, "file:///etc/passwd")  # noqa: SLF001
    with pytest.raises(ValueError, match="http"):
        browser._normalise_url(ctx, "ftp://example.com")  # noqa: SLF001


def test_the_browser_tool_is_not_safe_and_goes_through_the_keyword_gate(surfer: dict[str, Any]) -> None:
    """§11: `browser` is not a safe tool — the approval keyword check applies to it."""
    from agentdesk.runtime import approvals, toolkit

    assert "browser" not in toolkit.safe_names()
    assert "browser" not in approvals.NEVER_APPROVE

    config.update_settings({"approval_mode": "risky", "approval_keywords": ["payment"]})
    assert approvals.reason_for("browser", {"action": "open", "url": "https://example.com"}) is None
    reason = approvals.reason_for("browser", {"action": "open", "url": "https://shop/payment"})
    assert reason and "payment" in reason

    config.update_settings({"approval_mode": "all"})
    assert approvals.reason_for("browser", {"action": "open"}) is not None
    config.update_settings({"approval_mode": "off"})


def test_only_workers_and_the_administrator_get_the_browser(data_dir: Path) -> None:
    config.update_settings({"browser_enabled": True})
    for kind in ("worker", "administrator"):
        names = {t["name"] for t in tools.tools_for({"kind": kind, "id": 1, "name": kind})}
        assert "browser" in names
    concierge = {t["name"] for t in tools.tools_for({"kind": "concierge", "id": 1, "name": "c"})}
    assert "browser" not in concierge


async def test_cleanup_closes_a_task_session(surfer: dict[str, Any]) -> None:
    """`cleanup(task_id)` is what the orchestrator's task-end hook calls."""

    class FakeSession:
        def __init__(self) -> None:
            self.closed = False
            self.last_used = 0.0

        async def close(self) -> None:
            self.closed = True

    fake = FakeSession()
    browser._SESSIONS[77] = fake  # type: ignore[assignment]  # noqa: SLF001
    assert await browser.cleanup(77) == 1
    assert fake.closed and 77 not in browser._SESSIONS  # noqa: SLF001

    stale = FakeSession()
    browser._SESSIONS[78] = stale  # type: ignore[assignment]  # noqa: SLF001
    assert await browser.close_idle(max_idle=0.0) == 1
    assert stale.closed


async def test_cleanup_hooks_onto_the_orchestrator_when_it_can(surfer: dict[str, Any]) -> None:
    """§11: register with `orchestrator.on_task_end`; fall back to a sweeper if absent."""
    from agentdesk.runtime.inbox import orchestrator

    browser._cleanup_hooked = False  # noqa: SLF001
    browser._sweeper = None  # noqa: SLF001
    try:
        browser._ensure_cleanup()  # noqa: SLF001
        assert browser._cleanup_hooked is True  # noqa: SLF001
        assert browser._sweeper is None  # noqa: SLF001 - no sweeper needed
        assert browser._on_task_end in orchestrator._task_end  # noqa: SLF001

        # …and a task that ends really does close its browser.
        class FakeSession:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        fake = FakeSession()
        browser._SESSIONS[123] = fake  # type: ignore[assignment]  # noqa: SLF001
        await orchestrator._fire_task_end(123)  # noqa: SLF001
        assert fake.closed and 123 not in browser._SESSIONS  # noqa: SLF001
    finally:
        orchestrator._task_end.remove(browser._on_task_end)  # noqa: SLF001
        browser._cleanup_hooked = False  # noqa: SLF001


async def test_cleanup_falls_back_to_a_sweeper_without_the_hook(
    surfer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentdesk.runtime.inbox import orchestrator

    monkeypatch.delattr(type(orchestrator), "on_task_end", raising=False)
    browser._cleanup_hooked = False  # noqa: SLF001
    browser._sweeper = None  # noqa: SLF001
    try:
        browser._ensure_cleanup()  # noqa: SLF001
        assert browser._cleanup_hooked is False  # noqa: SLF001
        assert browser._sweeper is not None  # noqa: SLF001
    finally:
        await browser.shutdown()


# --------------------------------------------------------------------------- #
# Real Chromium (opt-in)
# --------------------------------------------------------------------------- #


@requires_browser
async def test_a_real_page_can_be_opened_read_and_photographed(surfer: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=surfer, task_id=99)
    page = ctx.workspace() / "page.html"
    page.write_text(
        "<html><head><title>Test Page</title></head><body><h1>Hello browser</h1>"
        "<a href='next.html'>Next page</a>"
        "<form><input id='q' name='q' placeholder='Search'></form></body></html>"
    )
    (ctx.workspace() / "next.html").write_text("<html><head><title>Next</title></head><body>Arrived</body></html>")

    try:
        opened = await tools.execute(ctx, "browser", {"action": "open", "url": f"file://{page}"})
        assert "Title: Test Page" in opened
        assert "Hello browser" in opened
        assert "Next page ->" in opened
        assert "selector=#q" in opened

        typed = await tools.execute(ctx, "browser", {"action": "type", "selector": "#q", "text": "hello"})
        assert "Typed 5 chars" in typed

        clicked = await tools.execute(ctx, "browser", {"action": "click", "selector": "Next page"})
        assert "Title: Next" in clicked

        back = await tools.execute(ctx, "browser", {"action": "back"})
        assert "Title: Test Page" in back

        shot = await tools.execute(ctx, "browser", {"action": "screenshot"})
        assert ".browser/shot-1.png" in shot
        assert (ctx.workspace() / ".browser" / "shot-1.png").is_file()

        described = await tools.execute(ctx, "view_image", {"path_or_url": ".browser/shot-1.png"})
        assert "[error]" not in described

        assert "Browser closed" in await tools.execute(ctx, "browser", {"action": "close"})
    finally:
        await browser.shutdown()


@requires_browser
async def test_a_bad_selector_comes_back_as_text_not_an_exception(surfer: dict[str, Any]) -> None:
    ctx = tools.ToolContext(agent=surfer, task_id=98)
    page = ctx.workspace() / "p.html"
    page.write_text("<html><body>nothing here</body></html>")
    try:
        await tools.execute(ctx, "browser", {"action": "open", "url": f"file://{page}"})
        out = await tools.execute(ctx, "browser", {"action": "click", "selector": "#missing"})
        assert out.startswith("[error] browser click")
        assert "#missing" in out
    finally:
        await browser.shutdown()
