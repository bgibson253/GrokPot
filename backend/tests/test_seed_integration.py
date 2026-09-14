"""Parent acceptance of the synthetic seed against normal backend initialization."""
from agentdesk import config, db, release_seed, store


def test_restored_seed_opens_with_normal_runtime_and_keeps_only_core_agents(data_dir, tmp_path):
    archive = tmp_path / "release.zip"
    release_seed.generate_archive(archive)
    restored = tmp_path / "restored"
    restored.mkdir()
    release_seed.restore_archive(archive, restored / "agentdesk.db")
    db.reset()
    config.set_data_dir(restored)
    try:
        db.init()
        core = db.with_session(store.ensure_core_agents)
        assert {row["name"] for row in core.values()} == {"Concierge", "Administrator"}
        assert db.with_session(store.list_projects) == []
        agents = db.with_session(store.list_agents)
        assert len(agents) == 2
        assert all(row["project_id"] is None for row in agents)
    finally:
        db.reset()
        config.set_data_dir(data_dir)
