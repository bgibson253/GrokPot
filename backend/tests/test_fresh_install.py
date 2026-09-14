"""Public-release defaults, isolated from the operator profile."""
from sqlalchemy import text

from agentdesk import config, db, email_vault, release_seed, social_vault, store, wallet
from agentdesk.runtime import custom_tools, skills, tools


def test_release_first_run_has_only_core_agents_and_zero_personal_state(data_dir, tmp_path):
    archive = tmp_path / "fresh.zip"
    release_seed.generate_archive(archive)
    profile = tmp_path / "new-user"
    profile.mkdir()
    release_seed.restore_archive(archive, profile / "agentdesk.db")
    db.reset()
    config.set_data_dir(profile)
    try:
        db.init()
        db.with_session(store.ensure_core_agents)
        assert skills.startup()["seeded"] == len(skills.STARTER_SKILLS)
        custom_tools.startup()
        agents = db.with_session(store.list_agents)
        assert {a["name"] for a in agents} == {"Concierge", "Administrator"}
        assert all(a["project_id"] is None for a in agents)
        expected = {"concierge": {"writing-style"}, "administrator": {"project-brief", "writing-style", "web-research", "code-review"}}
        for agent in agents:
            assert set(agent["skills"]) == expected[agent["kind"]]
            names = {t["name"] for t in tools.tools_for(agent)}
            assert "use_skill" in names and "finish" in names
            assert ("relay_to_administrator" in names) == (agent["kind"] == "concierge")
            if agent["kind"] == "administrator":
                assert {"create_project", "create_agent", "assign_task"} <= names
        def inspect(session):
            for table in ["projects", "plans", "tasks", "traces", "messages", "usage", "tool_usage", "memories", "skill_proposals", "approvals", "workflows", "cron_jobs", "deployments"]:
                assert session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() == 0, table
            assert session.execute(text("SELECT COUNT(*) FROM skills WHERE use_count != 0 OR last_used_at IS NOT NULL")).scalar() == 0
            assert session.execute(text("SELECT COUNT(*) FROM custom_tools WHERE enabled != 0")).scalar() == 0
        db.with_session(inspect)
        settings = config.get_settings().model_dump()
        for name, value in settings.items():
            if name.endswith("_api_key") or name in config.EXTRA_SECRET_FIELDS:
                assert not value, name
        for name in ["github_username", "vercel_team_id", "vercel_username", "cloudflare_account_id", "provider_accounts", "custom_providers", "mcp_servers"]:
            assert not settings[name], name
        assert settings["approval_mode"] == "risky"
        assert not email_vault.status()["exists"]
        assert not social_vault.status()["exists"]
        assert not wallet.status()["exists"]
    finally:
        db.reset()
        config.set_data_dir(data_dir)


def test_restarting_does_not_restore_removed_default_assignments(client):
    core = db.with_session(store.ensure_core_agents)
    for agent in core.values():
        db.with_session(store.set_agent_skills, agent["id"], [])
    assert skills.startup()["seeded"] == 0
    assert all(not a["skills"] for a in db.with_session(store.list_agents))


def test_existing_custom_assignments_are_preserved_on_first_catalogue_seed(data_dir):
    core = db.with_session(store.ensure_core_agents)
    # A nonempty catalogue must not be treated as a new installation.
    skills.create_skill(name="Custom", description="Fixture", body="Fixture", slug="custom")
    db.with_session(store.set_agent_skills, core["concierge"]["id"], ["custom"])
    assert skills.startup()["seeded"] == 0
    concierge = db.with_session(store.get_agent, core["concierge"]["id"])
    assert concierge["skills"] == ["custom"]
