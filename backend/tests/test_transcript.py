"""Per-agent transcript + direct messages."""

from __future__ import annotations


def _make_project(client):
    res = client.post("/api/projects", json={"name": "Trace Proj", "goal": "Test tracing."})
    assert res.status_code == 200
    return res.json()


def test_transcript_records_task_and_tool_calls(client):
    proj = _make_project(client)
    admin = next(a for a in client.get("/api/agents").json() if a["kind"] == "administrator")
    tr = client.get(f"/api/agents/{admin['id']}/transcript").json()["traces"]
    kinds = [t["kind"] for t in tr]
    assert kinds[0] == "task_start"
    assert "user" in kinds
    assert "tool_call" in kinds and "tool_result" in kinds
    assert kinds[-1] == "final"
    call = next(t for t in tr if t["kind"] == "tool_call")
    assert call["meta"]["tool"] == "create_project"
    assert all(t["agent_id"] == admin["id"] for t in tr)
    # every task_start / final carries the task it belongs to
    starts = [t for t in tr if t["kind"] == "task_start"]
    assert starts[0]["task_id"] is not None and starts[0]["meta"]["task"]["title"]
    assert proj["id"]


def test_direct_chat_with_worker_and_concierge(client):
    proj = _make_project(client)
    worker = proj["agents"][0]
    res = client.post(f"/api/agents/{worker['id']}/chat", json={"text": "Say hi"})
    assert res.status_code == 200
    body = res.json()
    assert body["queued"] is False and body["reply"]
    tr = client.get(f"/api/agents/{worker['id']}/transcript").json()["traces"]
    assert any(t["kind"] == "user" and t["content"] == "Say hi" for t in tr)
    assert tr[-1]["kind"] == "final"

    concierge = next(a for a in client.get("/api/agents").json() if a["kind"] == "concierge")
    res = client.post(f"/api/agents/{concierge['id']}/chat", json={"text": "hello"})
    assert res.status_code == 200 and res.json()["reply"]

    assert client.post(f"/api/agents/{worker['id']}/chat", json={"text": ""}).status_code == 400
    assert client.get("/api/agents/99999/transcript").status_code == 404
