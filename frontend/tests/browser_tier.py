"""Recommended-tier interaction against built UI; all network requests are mocked."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect

parser = argparse.ArgumentParser()
parser.add_argument("--evidence", type=Path, required=True)
args = parser.parse_args()
args.evidence.mkdir(parents=True, exist_ok=True)
dist = Path(__file__).resolve().parents[1] / "dist"
checks = []
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    context = browser.new_context(viewport={"width": 1440, "height": 1000}, service_workers="block")
    context.add_init_script('localStorage.setItem("agentdesk.selection", JSON.stringify({type:"agent",id:4}))')
    agent = dict(id=4, project_id=1, kind="worker", name="Tier Fixture", role="Frontend",
                 model="auto", recommended_tier="standard", status="red", skills=[],
                 effective_tools=[], effective_skills=[])
    project = dict(id=1, name="Fixture Project", status="active", agents=[agent], tasks=[])
    snapshot = dict(concierge=None, administrator=None, projects=[project],
                    agents=[agent], cron=[], pending_approvals=[])
    calls, errors, blocked = [], [], []
    state = {"fail": False, "hold": False, "pending": None}
    def route(req):
        path = urlparse(req.request.url).path
        data, status = [], 200
        if path == "/api/state":
            data = snapshot
        elif path == "/api/models":
            data = {"providers": [], "tier_models": {t: "fixture:" + t for t in ["frontier", "standard", "fast", "local"]}}
        elif path == "/api/agents/4" and req.request.method == "PATCH":
            body = req.request.post_data_json
            calls.append(body)
            if state["hold"]:
                state["pending"] = (req, body)
                return
            if state["fail"]:
                status, data = 500, {"detail": "Tier save failed"}
            else:
                agent.update(body)
                data = agent
        elif path.endswith("/transcript"):
            data = {"traces": []}
        elif path.startswith("/api/usage"):
            data = {"rows": [], "totals": {}}
        req.fulfill(status=status, content_type="application/json", body=json.dumps(data))
    def static(req):
        target = (dist / (urlparse(req.request.url).path.lstrip("/") or "index.html")).resolve()
        if target.is_relative_to(dist) and target.is_file():
            req.fulfill(path=str(target))
        else:
            req.fulfill(status=404)
    def block(req):
        blocked.append(req.request.url)
        req.abort()
    context.route("**/*", block)
    context.route("http://fixture.invalid/**", static)
    context.route("**/api/**", route)
    context.route_web_socket("**/*", lambda ws: ws.close())
    context.route_web_socket("**/ws*", lambda ws: ws.send(json.dumps({"type": "state_snapshot", "state": snapshot})))
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("http://fixture.invalid")
    tier = page.get_by_role("combobox", name="Recommended tier for Tier Fixture", exact=True)
    expect(tier).to_have_value("standard")
    assert tier.locator("option").all_text_contents() == ["frontier", "standard", "fast", "local"]
    tier.click()
    page.keyboard.press("Escape")
    tier.select_option("fast")
    expect(tier).to_have_value("fast")
    assert calls == [{"recommended_tier": "fast"}]
    expect(page.get_by_role("button", name="Model Auto · fast fast", exact=True)).to_be_visible()
    checks.append("click supported selector; PATCH contains only selected tier; refreshed card and Auto model agree")
    page.reload()
    expect(tier).to_have_value("fast")
    checks.append("saved tier survives normal state reload")
    # Reach it through real Tab navigation, then use native type-ahead and commit on Tab.
    page.locator("body").click(position={"x": 1, "y": 1})
    for _ in range(80):
        page.keyboard.press("Tab")
        if tier.evaluate("(el) => el === document.activeElement"):
            break
    expect(tier).to_be_focused()
    tier.press("s")
    tier.press("Tab")
    expect(tier).to_have_value("standard")
    assert calls[-1] == {"recommended_tier": "standard"}
    checks.append("Tab focus and type-ahead/Tab keyboard change save the selected tier")
    state["fail"] = True
    tier.select_option("local")
    expect(page.get_by_role("alert").filter(has_text="Tier save failed")).to_be_visible()
    expect(tier).to_have_value("standard")
    expect(tier).to_be_enabled()
    assert agent["recommended_tier"] == "standard"
    checks.append("failed save announces error and retains saved tier")
    state.update(fail=False, hold=True)
    tier.select_option("frontier")
    expect(tier).to_be_disabled()
    assert state["pending"] is not None
    req, body = state["pending"]
    agent.update(body)
    req.fulfill(content_type="application/json", body=json.dumps(agent))
    state["hold"] = False
    expect(tier).to_be_enabled()
    expect(tier).to_have_value("frontier")
    expect(page.get_by_role("alert").filter(has_text="Tier save failed")).to_have_count(0)
    checks.append("pending save disables selector; successful retry clears error and refreshes")
    agent["recommended_tier"] = None
    page.reload()
    expect(tier).to_have_value("")
    tier.select_option("local")
    expect(tier).to_have_value("local")
    checks.append("unset tier can be selected and saved")
    agent["model"] = "fixture:explicit"
    page.reload()
    tier.select_option("fast")
    expect(tier).to_have_value("fast")
    assert agent["model"] == "fixture:explicit"
    assert all(set(body) == {"recommended_tier"} for body in calls)
    checks.append("explicit model remains unchanged when its recommendation changes")
    page.screenshot(path=str(args.evidence / "tier-selector.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    expect(tier).to_be_visible()
    box = tier.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
    page.screenshot(path=str(args.evidence / "tier-selector-mobile.png"), full_page=True)
    checks.append("tier control remains visible within a 390px viewport")
    assert not errors, errors
    assert not blocked, blocked
    checks.append("no browser errors or external network requests")
    context.close()
    browser.close()
(args.evidence / "results.json").write_text(json.dumps({"passed": len(checks), "checks": checks, "patches": calls}, indent=2) + "\n")
print(json.dumps(checks, indent=2))
