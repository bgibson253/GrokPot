"""Browser automation with Playwright (v3 §11) — an optional dependency.

Playwright is deliberately *not* in ``requirements.txt``: it pulls a ~150 MB Chromium
and most users never need it. Everything here therefore has to work three ways:

* the package is missing → the tool returns ``[browser unavailable] install with: …``
  and ``GET /api/browser/status`` explains what to do;
* the package is there but the browser binary is not → same, with a different reason;
* both present → one headless Chromium per agent task, reused across tool calls and
  closed when the task ends.

Sessions are keyed by task id. Cleanup registers itself with
``orchestrator.on_task_end`` the first time the tool runs; on an orchestrator without
that hook a five-minute sweeper closes idle sessions instead, so a forgotten Chromium
cannot pile up either way.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..events import bus
from . import toolkit

log = logging.getLogger("agentdesk.browser")

INSTALL_CMD = "pip install playwright && playwright install chromium"
UNAVAILABLE_PREFIX = "[browser unavailable]"

#: Readable page text handed back to the model.
MAX_PAGE_CHARS = 12_000
MAX_LINKS = 60
MAX_FIELDS = 40
#: A page that never settles must not hang the agent's queue.
NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 15_000

#: Close a session after this long without a tool call (fallback when the orchestrator
#: has no ``on_task_end`` hook).
IDLE_SECONDS = 300.0
SWEEP_SECONDS = 300.0

ACTIONS: tuple[str, ...] = (
    "open",
    "click",
    "type",
    "press",
    "scroll",
    "screenshot",
    "back",
    "close",
)

_STATUS_TTL = 30.0
_status_cache: tuple[float, dict[str, Any]] | None = None

#: task id -> its browser. Guarded by nothing on purpose: every mutation below is a
#: plain dict operation with no ``await`` in the middle, so the event loop cannot
#: interleave two of them. An ``asyncio.Lock`` here would bind itself to whichever loop
#: first contended for it and then refuse to work on any later one.
_SESSIONS: dict[int, BrowserSession] = {}
_cleanup_hooked = False
_sweeper: asyncio.Task[None] | None = None
_install_task: asyncio.Task[None] | None = None


# --------------------------------------------------------------------------- #
# Availability
# --------------------------------------------------------------------------- #


def installed() -> bool:
    """Whether the ``playwright`` package can be imported."""
    try:
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):  # pragma: no cover - broken install
        return False


async def status(force: bool = False) -> dict[str, Any]:
    """``{available, reason, install_cmd, …}`` for ``GET /api/browser/status``.

    Cached for 30 s: probing the browser binary starts Playwright's node driver, which
    is too slow to do on every poll of the settings screen.
    """
    global _status_cache
    now = time.monotonic()
    if not force and _status_cache is not None and now - _status_cache[0] < _STATUS_TTL:
        return dict(_status_cache[1])
    payload = await _probe()
    _status_cache = (now, payload)
    return dict(payload)


def forget_status() -> None:
    """Drop the cached probe (after an install, or when a test changes the world)."""
    global _status_cache
    _status_cache = None


async def _probe() -> dict[str, Any]:
    settings = config.get_settings()
    base: dict[str, Any] = {
        "available": False,
        "reason": "",
        "install_cmd": INSTALL_CMD,
        "enabled": bool(settings.browser_enabled),
        "headless": bool(settings.browser_headless),
        "playwright_installed": installed(),
        "browser_installed": False,
        "version": None,
        "executable": None,
        "installing": _install_task is not None and not _install_task.done(),
        "sessions": len(_SESSIONS),
    }
    if not base["playwright_installed"]:
        base["reason"] = "The `playwright` package is not installed."
        return base
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001 - a broken install must not 500 the endpoint
        base["reason"] = f"Playwright could not be imported: {exc}"
        return base
    try:
        import playwright as playwright_pkg

        base["version"] = getattr(playwright_pkg, "__version__", None)
    except Exception as exc:  # noqa: BLE001 - the version is cosmetic  # pragma: no cover
        log.debug("could not read the playwright version: %s", exc)
    try:
        async with async_playwright() as driver:
            executable = driver.chromium.executable_path
    except Exception as exc:  # noqa: BLE001 - driver missing, sandbox, etc.
        base["reason"] = f"Playwright's driver could not start: {exc}"
        return base
    base["executable"] = executable
    downloaded = bool(executable) and await asyncio.to_thread(Path(executable or ".").exists)
    if not downloaded:
        base["browser_installed"] = False
        base["reason"] = "Chromium is not downloaded yet — run `playwright install chromium`."
        return base
    base["browser_installed"] = True
    base["available"] = True
    return base


def unavailable_message(reason: str = "") -> str:
    detail = f" {reason}" if reason else ""
    return f"{UNAVAILABLE_PREFIX}{detail} install with: {INSTALL_CMD}"


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #


@dataclass
class BrowserSession:
    """One headless Chromium (plus its page) for one agent task."""

    key: int
    driver: Any = None
    browser: Any = None
    page: Any = None
    shots: int = 0
    last_used: float = field(default_factory=time.monotonic)

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        settings = config.get_settings()
        self.driver = await async_playwright().start()
        # Every session, including email signup, honours the Settings headless switch
        # (default on): nothing opens a browser window on the user's screen.
        self.browser = await self.driver.chromium.launch(headless=bool(settings.browser_headless))
        self.page = await self.browser.new_page()
        self.page.set_default_timeout(ACTION_TIMEOUT_MS)
        self.page.set_default_navigation_timeout(NAV_TIMEOUT_MS)

    async def close(self) -> None:
        for closer in (
            getattr(self.browser, "close", None),
            getattr(self.driver, "stop", None),
        ):
            if closer is None:
                continue
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001 - best-effort teardown
                log.debug("closing the browser for %s failed: %s", self.key, exc)
        self.browser = None
        self.driver = None
        self.page = None

    def touch(self) -> None:
        self.last_used = time.monotonic()


def _key(ctx: Any) -> int:
    """Session key: the task id, or a negative agent id for a task-less call."""
    agent_id = getattr(ctx, "agent_id", 0) or 0
    # Email signup progress must survive between Create/Continue tasks. Keep that
    # session across task completion; explicit close, vault lock and shutdown still close it.
    if agent_id and agent_id == getattr(config.get_settings(), 'email_agent_id', None):
        return -int(agent_id)
    task_id = getattr(ctx, "task_id", None)
    if task_id:
        return int(task_id)
    agent_id = getattr(ctx, "agent_id", 0) or 0
    return -int(agent_id) or -1


async def session_for(ctx: Any) -> BrowserSession:
    """The task's session, started on first use.

    One agent runs one tool call at a time, so two calls never race to open the same
    task's browser; the key is reserved before the launch anyway, so a cleanup that
    lands mid-launch still finds something to close.
    """
    key = _key(ctx)
    existing = _SESSIONS.get(key)
    if existing is not None and existing.page is not None:
        existing.touch()
        return existing
    session = BrowserSession(key=key)
    _SESSIONS[key] = session
    try:
        await session.start()
    except BaseException:
        _SESSIONS.pop(key, None)
        raise
    scratch = getattr(ctx, "scratch", None)
    if isinstance(scratch, dict):
        scratch["browser"] = session
    _ensure_cleanup()
    return session


async def cleanup(task_id: int | None = None) -> int:
    """Close the session(s) for one task (or every session when ``task_id`` is None)."""
    keys = [int(task_id)] if task_id is not None else list(_SESSIONS)
    sessions = [_SESSIONS.pop(key) for key in keys if key in _SESSIONS]
    for session in sessions:
        await session.close()
    return len(sessions)


async def close_all() -> int:
    return await cleanup(None)


async def close_idle(max_idle: float = IDLE_SECONDS) -> int:
    """Close sessions untouched for ``max_idle`` seconds."""
    now = time.monotonic()
    stale = [key for key, session in _SESSIONS.items() if now - session.last_used > max_idle]
    sessions = [_SESSIONS.pop(key) for key in stale]
    for session in sessions:
        await session.close()
    if sessions:
        log.info("closed %s idle browser session(s)", len(sessions))
    return len(sessions)


async def _on_task_end(task_id: int, *args: Any, **kwargs: Any) -> None:
    """Orchestrator callback: a task finished, so its browser can go."""
    await cleanup(int(task_id))


def _ensure_cleanup() -> None:
    """Hook task-end cleanup once, falling back to an idle sweeper.

    ``Orchestrator.on_task_end`` is Stream A's; when it is not there yet a five-minute
    sweeper closes idle sessions so nothing leaks in the meantime.
    """
    global _cleanup_hooked, _sweeper
    if _cleanup_hooked:
        return
    from .inbox import orchestrator

    hook = getattr(orchestrator, "on_task_end", None)
    if callable(hook):
        try:
            hook(_on_task_end)
            _cleanup_hooked = True
            log.debug("browser cleanup registered with orchestrator.on_task_end")
            return
        except Exception as exc:  # noqa: BLE001 - fall back to the sweeper
            log.warning("orchestrator.on_task_end refused the browser cleanup: %s", exc)
    if _sweeper is None or _sweeper.done():
        try:
            _sweeper = asyncio.create_task(_sweep_loop(), name="browser-idle-sweep")
        except RuntimeError:  # pragma: no cover - no running loop
            return
        log.info(
            "orchestrator has no on_task_end hook — closing idle browsers every %ss instead",
            int(SWEEP_SECONDS),
        )


async def _sweep_loop(interval: float = SWEEP_SECONDS) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await close_idle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("idle browser sweep failed: %s", exc)


async def shutdown() -> None:
    """Stop the sweeper and close every browser (app shutdown, tests)."""
    global _sweeper, _cleanup_hooked
    task, _sweeper = _sweeper, None
    _cleanup_hooked = False
    if task is not None and not task.done():
        task.cancel()
        with suppress(BaseException):  # draining on shutdown
            await task
    await close_all()


# --------------------------------------------------------------------------- #
# Page reading
# --------------------------------------------------------------------------- #


async def _page_report(page: Any, note: str = "") -> str:
    title = ""
    url = ""
    try:
        title = await page.title()
        url = page.url
    except Exception as exc:  # noqa: BLE001 - a closed page still owes us a message
        return f"[error] browser: could not read the page ({exc})."
    text = await _readable_text(page)
    links = await _links(page)
    fields = await _fields(page)

    lines = [f"Title: {title or '(none)'}", f"URL: {url}"]
    if note:
        lines.append(note)
    lines.append("")
    lines.append("Text:")
    lines.append(text or "(no readable text)")
    if links:
        lines += ["", f"Links ({len(links)}):"]
        lines += [f"- {label} -> {href}" for label, href in links]
    if fields:
        lines += ["", f"Form fields ({len(fields)}):"]
        lines += [f"- {field_desc}" for field_desc in fields]
    return "\n".join(lines)


#: Child frames whose text/fields are reported alongside the main document. Signup
#: pages (Proton's username challenge, reCAPTCHA) render real inputs inside iframes.
MAX_FRAMES = 8
MAX_FRAME_CHARS = 1_500


def _frames(page: Any) -> list[Any]:
    """The main frame first, then every child frame; a page without frames is itself."""
    frames = list(getattr(page, "frames", None) or [])
    if not frames:
        return [page]
    main = getattr(page, "main_frame", None)
    ordered = [f for f in frames if f is main] + [f for f in frames if f is not main]
    return ordered[: MAX_FRAMES + 1]


async def _frame_label(frame: Any) -> str:
    """``iframe title`` when it has one, else the frame's host — what a model can name."""
    with suppress(Exception):
        element = await frame.frame_element()
        title = await element.get_attribute("title") or await element.get_attribute("name")
        if title:
            return str(title).strip()[:60]
    url = str(getattr(frame, "url", "") or "")
    from urllib.parse import urlsplit

    return urlsplit(url).hostname or url[:60] or "frame"


async def _first_visible(locator: Any, limit: int = 20) -> Any:
    """The first visible match of ``locator`` or ``None`` (hidden twins are skipped)."""
    try:
        total = await locator.count()
    except Exception:  # noqa: BLE001 - not a usable selector here
        return None
    for index in range(min(int(total or 0), limit)):
        candidate = locator.nth(index)
        try:
            if await candidate.is_visible():
                return candidate
        except Exception as exc:  # noqa: BLE001 - detached mid-check
            log.debug("visibility check failed: %s", exc)
    return None


_TEXT_JS = "() => (document.body && document.body.innerText) ? document.body.innerText : ''"


async def _readable_text(page: Any) -> str:
    try:
        text = await page.evaluate(_TEXT_JS)
    except Exception as exc:  # noqa: BLE001
        return f"(could not read the text: {exc})"
    collapsed = "\n".join(line.strip() for line in str(text or "").splitlines() if line.strip())
    for frame in _frames(page)[1:]:
        try:
            inner = await frame.evaluate(_TEXT_JS)
        except Exception as exc:  # noqa: BLE001 - a frame may be detached or opaque
            log.debug("could not read a frame's text: %s", exc)
            continue
        lines = [line.strip() for line in str(inner or "").splitlines() if line.strip()]
        if not lines:
            continue
        body = "\n".join(lines)[:MAX_FRAME_CHARS]
        collapsed += f"\n[frame: {await _frame_label(frame)}]\n{body}"
    if len(collapsed) > MAX_PAGE_CHARS:
        return collapsed[:MAX_PAGE_CHARS] + f"\n… [truncated at {MAX_PAGE_CHARS} chars]"
    return collapsed


async def _links(page: Any) -> list[tuple[str, str]]:
    try:
        raw = await page.evaluate(
            "(limit) => Array.from(document.querySelectorAll('a[href]'))"
            ".slice(0, limit).map(a => [ (a.innerText || a.getAttribute('aria-label') || '')"
            ".trim().slice(0, 80), a.href ])",
            MAX_LINKS,
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("could not list links: %s", exc)
        return []
    out: list[tuple[str, str]] = []
    for entry in raw or []:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            label = str(entry[0] or "(no text)")
            out.append((label, str(entry[1] or "")))
    return out


_FIELDS_JS = (
    "(limit) => Array.from(document.querySelectorAll('input,textarea,select'))"
    ".slice(0, limit).map(el => ({tag: el.tagName.toLowerCase(), type: el.type || '',"
    " name: el.name || '', id: el.id || '',"
    " placeholder: el.placeholder || '', label: (el.labels && el.labels[0])"
    " ? el.labels[0].innerText.trim().slice(0,60) : '',"
    " hidden: !(el.offsetWidth || el.offsetHeight || el.getClientRects().length)}))"
)


async def _fields(page: Any) -> list[str]:
    """Inputs of the main document and of its frames (``frame=…``); hidden ones say so.

    Sites that guard signup put the real input inside an iframe and keep a hidden
    twin in the main document; naming both lets the model pick the visible one.
    """
    out: list[str] = []
    for position, frame in enumerate(_frames(page)):
        try:
            raw = await frame.evaluate(_FIELDS_JS, MAX_FIELDS)
        except Exception as exc:  # noqa: BLE001
            log.debug("could not list form fields: %s", exc)
            continue
        label = await _frame_label(frame) if position else ""
        for entry in raw or []:
            if not isinstance(entry, dict):
                continue
            if len(out) >= MAX_FIELDS:
                return out
            if entry.get("type") == "hidden":
                continue
            bits = [str(entry.get("tag") or "input")]
            if entry.get("type"):
                bits.append(f"type={entry['type']}")
            for key in ("name", "id", "placeholder", "label"):
                if entry.get(key):
                    bits.append(f"{key}={entry[key]!r}")
            selector = ""
            if entry.get("id"):
                selector = f"#{entry['id']}"
            elif entry.get("name"):
                selector = f"[name={entry['name']!r}]"
            if selector:
                bits.append(f"selector={selector}")
            if label:
                bits.append(f"frame={label!r}")
            if entry.get("hidden"):
                bits.append("(hidden — use the visible one)")
            out.append(" ".join(bits))
    return out


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #


async def _locate(page: Any, selector: str) -> Any:
    """A locator for a CSS selector, or for visible text when it is not one.

    Models mix the two freely ("#search", "Sign in"), so try both and prefer whichever
    actually matches. When neither does, hand back the locator for what was asked for —
    the timeout message then names the selector the model chose, not a text search it
    never made.

    Every frame is searched, main document first, and a *visible* match wins over a
    hidden one: signup pages keep a hidden twin of an iframe-hosted input in the main
    document, and filling that twin only ever times out.
    """
    text = (selector or "").strip()
    if not text:
        raise ValueError("this action needs a selector or some visible text.")
    looks_like_css = text.startswith((".", "#", "[", "//")) or any(ch in text for ch in ("=", ">", ":"))
    fallback: Any = None
    scopes = _frames(page)
    if looks_like_css or " " not in text:
        for scope in scopes:
            try:
                candidate = scope.locator(text)
                if not await candidate.count():
                    continue
            except Exception as exc:  # noqa: BLE001 - an invalid selector falls back to text
                log.debug("selector %r is not usable as CSS: %s", text, exc)
                break
            visible = await _first_visible(candidate)
            if visible is not None:
                return visible
            fallback = fallback or candidate
    for scope in scopes:
        try:
            by_text = scope.get_by_text(text, exact=False)
            if await by_text.count():
                return (await _first_visible(by_text)) or by_text.first
        except Exception as exc:  # noqa: BLE001 - a bad text query is not fatal either
            log.debug("text lookup for %r failed: %s", text, exc)
    return (fallback or page.get_by_text(text, exact=False)).first


async def run(ctx: Any, args: dict[str, Any]) -> str:
    """The ``browser`` tool. Every failure comes back as text, never as an exception."""
    settings = config.get_settings()
    if not settings.browser_enabled:
        return f"{UNAVAILABLE_PREFIX} browser automation is switched off in Settings → Safety."
    action = str(args.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return f"[error] browser: unknown action '{action}'. Use one of: {', '.join(ACTIONS)}."

    state = await status()
    if not state["available"]:
        return unavailable_message(state["reason"])

    if action == "close":
        closed = await cleanup(_key(ctx))
        return "Browser closed." if closed else "No browser was open."

    try:
        session = await session_for(ctx)
    except Exception as exc:  # noqa: BLE001 - a launch failure is a tool result
        forget_status()
        return unavailable_message(f"Chromium would not start ({exc}).")

    session.touch()
    try:
        return await _dispatch(ctx, session, action, args)
    except Exception as exc:  # noqa: BLE001 - errors are returned as text (§11)
        log.info("browser %s failed: %s", action, exc)
        return f"[error] browser {action}: {_short(exc)}"


async def _dispatch(ctx: Any, session: BrowserSession, action: str, args: dict[str, Any]) -> str:
    page = session.page
    url = str(args.get("url") or "").strip()
    selector = str(args.get("selector") or args.get("text_selector") or "").strip()
    text = str(args.get("text") or "")

    if action == "open":
        if not url:
            return "[error] browser open needs a url."
        try:
            url = _normalise_url(ctx, url)
        except ValueError as exc:
            return f"[error] browser open: {exc}"
        await page.goto(url, wait_until="domcontentloaded")
        return await _page_report(page)

    if action == "click":
        locator = await _locate(page, selector or text)
        await locator.click()
        await _settle(page)
        return await _page_report(page, note=f"(clicked {selector or text!r})")

    if action == "type":
        locator = await _locate(page, selector)
        await locator.fill(text)
        if args.get("enter") or str(args.get("key") or "").lower() == "enter":
            await locator.press("Enter")
            await _settle(page)
            return await _page_report(page, note=f"(typed into {selector!r} and pressed Enter)")
        return f"Typed {len(text)} chars into {selector!r}."

    if action == "press":
        key = str(args.get("key") or "").strip()
        if not key:
            return "[error] browser press needs a key (for example 'Enter' or 'PageDown')."
        await page.keyboard.press(key)
        await _settle(page)
        return await _page_report(page, note=f"(pressed {key})")

    if action == "scroll":
        direction = (str(args.get("direction") or text or "down")).strip().lower()
        delta = -900 if direction.startswith("up") else 900
        await page.mouse.wheel(0, delta)
        await asyncio.sleep(0.2)
        return await _page_report(page, note=f"(scrolled {'up' if delta < 0 else 'down'})")

    if action == "screenshot":
        return await _screenshot(ctx, session)

    if action == "back":
        await page.go_back(wait_until="domcontentloaded")
        return await _page_report(page, note="(went back)")

    return f"[error] browser: unknown action '{action}'."  # pragma: no cover - guarded above


def _normalise_url(ctx: Any, url: str) -> str:
    """``example.com`` → ``https://example.com``; ``file://`` only inside the workspace.

    A browser that can open ``file:///etc/passwd`` would walk straight around the
    sandbox the file tools enforce, so local files are allowed only under the project
    workspace — enough to preview a page the agent just wrote.
    """
    text = url.strip()
    lowered = text.lower()
    if lowered.startswith("file://"):
        from urllib.parse import unquote, urlparse

        target = Path(unquote(urlparse(text).path)).resolve()
        root = Path(ctx.workspace()).resolve() if hasattr(ctx, "workspace") else None
        if root is None or (target != root and root not in target.parents):
            raise ValueError("file:// URLs must point inside the project workspace.")
        if not target.exists():
            raise ValueError(f"no such file: {target}")
        return target.as_uri()
    if lowered.startswith(("http://", "https://")):
        return text
    if "://" in text:
        raise ValueError(f"only http(s) and workspace file:// URLs are allowed, not '{text}'.")
    return f"https://{text}"


async def _settle(page: Any) -> None:
    """Give a click/press a moment to navigate, without failing when it does not."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=5_000)
    except Exception as exc:  # noqa: BLE001 - an in-page action never navigates
        log.debug("no navigation after the action: %s", exc)


def _shot_target(workspace: Path, index: int) -> tuple[Path, str]:
    """``<workspace>/.browser/shot-N.png`` plus the path the agent should quote."""
    root = workspace.resolve()
    folder = root / ".browser"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"shot-{index}.png"
    try:
        relative = str(path.relative_to(root))
    except ValueError:  # pragma: no cover - the workspace is always the parent
        relative = str(path)
    return path, relative


async def _screenshot(ctx: Any, session: BrowserSession) -> str:
    workspace = Path(ctx.workspace()) if hasattr(ctx, "workspace") else Path.cwd()
    session.shots += 1
    path, relative = await asyncio.to_thread(_shot_target, workspace, session.shots)
    await session.page.screenshot(path=str(path), full_page=False)
    size = await asyncio.to_thread(lambda: path.stat().st_size)
    return (
        f"Saved a screenshot to {relative} ({size // 1024} KB). "
        f"Call view_image('{relative}') to see what is on it."
    )


def _short(exc: Exception, limit: int = 400) -> str:
    text = " ".join(str(exc).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# Install (§11): pip install playwright && playwright install chromium
# --------------------------------------------------------------------------- #


def install_commands() -> list[list[str]]:
    """Install Chromium in the user cache without modifying a bundled runtime."""
    commands = []
    if not installed():
        commands.append([sys.executable, "-m", "pip", "install", "playwright"])
    commands.append([sys.executable, "-m", "playwright", "install", "chromium"])
    return commands


def _publish_install(status_name: str, line: str = "") -> None:
    bus.publish("browser_install", status=status_name, line=line)


def _stream(command: list[str]) -> int:
    """Run one install step, publishing every output line over the websocket."""
    _publish_install("running", "$ " + " ".join(command))
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert process.stdout is not None
    for raw in process.stdout:
        line = raw.rstrip()
        if line:
            _publish_install("running", line)
    process.stdout.close()
    return process.wait()


def _install_blocking() -> bool:
    for command in install_commands():
        try:
            code = _stream(command)
        except Exception as exc:  # noqa: BLE001 - report, never raise into the thread
            _publish_install("failed", f"{' '.join(command)} could not start: {exc}")
            return False
        if code != 0:
            _publish_install("failed", f"{' '.join(command)} exited with {code}")
            return False
    return True


async def install() -> dict[str, Any]:
    """Install Playwright + Chromium in the background, streaming WS ``browser_install``."""
    global _install_task
    if _install_task is not None and not _install_task.done():
        return {"started": False, "reason": "An install is already running."}

    async def runner() -> None:
        _publish_install("started")
        ok = await asyncio.to_thread(_install_blocking)
        forget_status()
        state = await status(force=True)
        if ok and state["available"]:
            _publish_install("done", "Playwright and Chromium are ready.")
        else:
            _publish_install("failed", state.get("reason") or "The install did not complete.")

    _install_task = asyncio.create_task(runner(), name="browser-install")
    return {"started": True, "commands": [" ".join(c) for c in install_commands()]}


def installing() -> bool:
    return _install_task is not None and not _install_task.done()


# --------------------------------------------------------------------------- #
# Tool registration
# --------------------------------------------------------------------------- #

BROWSER_SCHEMA: dict[str, Any] = {
    "name": "browser",
    "description": (
        "Drive a real headless Chromium: the way to reach anything `web_fetch` cannot — "
        "pages that need JavaScript, a login, a click, a search box, or a form. Start "
        "with action='open' and a url; it returns the title, URL, readable text, the "
        "links and the form fields, so you can pick your next selector from that. Then "
        "'click' (a CSS selector or the visible text), 'type' (selector + text, set "
        "enter=true to submit), 'press' (a key like Enter or PageDown), 'scroll' "
        "(direction up/down), 'back', 'screenshot' (saves a PNG in the workspace — read "
        "it with view_image), and 'close' when you are done. The browser stays open "
        "between calls for this task, so open once and keep acting on the same page. "
        "Prefer `web_fetch` for a plain article: it is faster and cheaper."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": "What to do.",
            },
            "url": {"type": "string", "description": "For 'open': the page to load."},
            "selector": {
                "type": "string",
                "description": (
                    "For 'click' and 'type': a CSS selector (#id, .class, [name='q']) or "
                    "the visible text of the element."
                ),
            },
            "text": {"type": "string", "description": "For 'type': the text to enter."},
            "enter": {
                "type": "boolean",
                "description": "For 'type': press Enter afterwards (submits most forms).",
            },
            "key": {"type": "string", "description": "For 'press': a key name, e.g. 'Enter'."},
            "direction": {
                "type": "string",
                "description": "For 'scroll': 'down' (default) or 'up'.",
            },
        },
        "required": ["action"],
    },
}


def _enabled(settings: config.Settings) -> bool:
    return bool(settings.browser_enabled)


#: Worker, lead and Administrator, and **not** safe: a browser reaches the outside world,
#: so it goes through the same approval keyword check as the other risky tools.
toolkit.register(
    BROWSER_SCHEMA,
    run,
    kinds=("worker", "lead", "administrator"),
    enabled=_enabled,
    safe=False,
    tags=("browser",),
)
