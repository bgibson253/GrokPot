from pathlib import Path

from agentdesk import db, store


def project():
    return db.with_session(store.create_project, 'Document test')


def test_document_roundtrip_and_conflict(client):
    p = project()
    url = f"/api/projects/{p['id']}/document"
    initial = client.get(url).json()
    response = client.put(url, json={'content': '# Notes\n日本語\n', 'version': initial['version']})
    assert response.status_code == 200
    saved = response.json()
    assert client.get(url).json() == saved
    path = Path(p['workspace_path']) / 'PROJECT.md'
    assert path.read_text() == '# Notes\n日本語\n'
    path.write_text('Agent update')
    assert client.put(url, json={'content': 'stale', 'version': saved['version']}).status_code == 409
    assert path.read_text() == 'Agent update'


def test_missing_empty_and_unknown(client):
    p = project()
    path = Path(p['workspace_path']) / 'PROJECT.md'
    path.unlink(missing_ok=True)
    url = f"/api/projects/{p['id']}/document"
    assert client.get(url).json() == {'content': '', 'version': None, 'exists': False}
    assert client.put(url, json={'content': '', 'version': None}).status_code == 200
    assert client.get(url).json()['exists'] is True
    assert client.get('/api/projects/999999/document').status_code == 404


def test_reject_unsafe_and_unreadable_documents(client, tmp_path):
    p = project()
    path = Path(p['workspace_path']) / 'PROJECT.md'
    path.unlink(missing_ok=True)
    outside = tmp_path / 'outside'
    outside.write_text('private')
    path.symlink_to(outside)
    url = f"/api/projects/{p['id']}/document"
    assert client.get(url).status_code == 409
    assert client.put(url, json={'content': 'overwrite'}).status_code == 409
    assert outside.read_text() == 'private'
    path.unlink()
    path.write_bytes(b'\xff')
    assert client.get(url).status_code == 409
    path.write_bytes(b'a' * (2 * 1024 * 1024 + 1))
    assert client.get(url).status_code == 413


def test_directory_is_not_a_document(client):
    p = project()
    path = Path(p['workspace_path']) / 'PROJECT.md'
    path.unlink(missing_ok=True)
    path.mkdir()
    assert client.get(f"/api/projects/{p['id']}/document").status_code == 409
