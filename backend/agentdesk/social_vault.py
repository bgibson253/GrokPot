"""Connected social-media accounts, encrypted at rest like the email vault.

One record per account: the provider, the verified handle, the instance/service the
account lives on, the credentials the provider client needs, and ``agent_ids`` — the
agents allowed to act through it (the per-account grant the Connected Accounts settings
edit). Public records never include credentials.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from . import config
from .wallet import _derive

#: Providers behind the one ``social_account`` interface (runtime/social_providers.py).
PROVIDERS = {
    'x': {'label': 'X (Twitter)', 'instance': 'https://api.x.com', 'fixed_instance': True},
    'bluesky': {'label': 'Bluesky', 'instance': 'https://bsky.social', 'fixed_instance': False},
    'mastodon': {'label': 'Mastodon', 'instance': '', 'fixed_instance': False},
    'linkedin': {'label': 'LinkedIn', 'instance': 'https://api.linkedin.com', 'fixed_instance': True},
    'youtube': {'label': 'YouTube', 'instance': 'https://www.googleapis.com', 'fixed_instance': True},
}
PUBLIC_FIELDS = ('id', 'provider', 'handle', 'display_name', 'instance', 'auth', 'agent_ids', 'created_at')
_lock = threading.RLock()
_key: bytes | None = None
_key_path: str | None = None


def _path():
    return config.data_dir() / 'social-accounts.enc'


def _read():
    if _key is None or _key_path != str(_path()):
        raise ValueError('Social vault is locked. Unlock it in Settings → Connected Accounts.')
    try:
        return json.loads(Fernet(_key).decrypt(json.loads(_path().read_text())['data'].encode()))
    except (InvalidToken, KeyError, OSError, json.JSONDecodeError):
        raise ValueError('Social vault could not be opened.') from None


def _write(data, salt=None):
    if _key is None:
        raise ValueError('Social vault is locked.')
    path = _path()
    if salt is None:
        salt = json.loads(path.read_text())['salt']
    envelope = {'salt': salt, 'data': Fernet(_key).encrypt(json.dumps(data).encode()).decode()}
    fd, tmp = tempfile.mkstemp(prefix='.social-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(envelope, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def public(record):
    return {k: record[k] for k in PUBLIC_FIELDS}


def status():
    with _lock:
        locked = _key is None or _key_path != str(_path())
        return {'exists': _path().exists(), 'locked': locked,
                'accounts': [] if locked else [public(r) for r in _read()['accounts']]}


def unlock(password):
    global _key, _key_path
    with _lock:
        # A failed unlock always leaves the vault locked.
        _key = _key_path = None
        if not _path().exists():
            if len(password) < 12:
                raise ValueError('Use a vault password of at least 12 characters.')
            salt = os.urandom(16)
            _key, _key_path = _derive(password, salt), str(_path())
            try:
                _write({'accounts': []}, base64.b64encode(salt).decode())
            except BaseException:
                _key = _key_path = None
                raise
        else:
            try:
                envelope = json.loads(_path().read_text())
                candidate = _derive(password, base64.b64decode(envelope['salt']))
                Fernet(candidate).decrypt(envelope['data'].encode())
            except (InvalidToken, KeyError, ValueError):
                raise ValueError('Incorrect vault password or damaged vault.') from None
            _key, _key_path = candidate, str(_path())
        return status()


def lock():
    global _key, _key_path
    with _lock:
        _key = _key_path = None
        return status()


def instance_url(provider, value):
    """The HTTPS origin an account lives on (Mastodon server, Bluesky PDS, the X API)."""
    if provider not in PROVIDERS:
        raise ValueError('Choose a supported social provider.')
    meta = PROVIDERS[provider]
    if meta['fixed_instance']:
        return meta['instance']
    value = (value or '').strip() or meta['instance']
    if not value:
        raise ValueError('Enter the server URL, such as https://mastodon.social.')
    if '://' not in value:
        value = 'https://' + value
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise ValueError('Server must be an HTTPS origin, such as https://mastodon.social.')
    return f'https://{parsed.netloc.lower()}'


def add(provider, handle, instance, auth, credentials, display_name='', agent_ids=(), user_id=''):
    """Store a verified account. ``auth`` names the credential shape the provider client uses."""
    with _lock:
        data = _read()
        instance = instance_url(provider, instance)
        handle = str(handle or '').strip().lstrip('@')
        if not handle:
            raise ValueError('The provider did not return an account handle.')
        if not isinstance(credentials, dict) or not credentials:
            raise ValueError('Missing account credentials.')
        for existing in data['accounts']:
            if existing['provider'] == provider and existing['instance'] == instance and existing['handle'].lower() == handle.lower():
                raise ValueError(f'@{handle} is already connected. Remove it first to replace its credentials.')
        record = {'id': secrets.token_hex(12), 'provider': provider, 'handle': handle,
                  'display_name': str(display_name or '')[:200], 'instance': instance, 'auth': auth,
                  'user_id': str(user_id or ''), 'credentials': credentials,
                  'agent_ids': sorted({int(i) for i in agent_ids}),
                  'created_at': datetime.now(timezone.utc).isoformat()}
        data['accounts'].append(record)
        _write(data)
        return public(record)


def get(account_id, agent_id=None):
    """The full record (with credentials). With ``agent_id`` the account must be enabled for it."""
    with _lock:
        record = next((r for r in _read()['accounts'] if r['id'] == account_id), None)
        if record is None:
            raise ValueError('No such connected account.')
        if agent_id is not None and int(agent_id) not in record['agent_ids']:
            raise ValueError('This account is not enabled for this agent. Enable it in Settings → Connected Accounts.')
        return record


def set_agent(account_id, agent_id, enabled):
    with _lock:
        data = _read()
        record = next((r for r in data['accounts'] if r['id'] == account_id), None)
        if record is None:
            raise ValueError('No such connected account.')
        ids = set(record['agent_ids'])
        ids.add(int(agent_id)) if enabled else ids.discard(int(agent_id))
        record['agent_ids'] = sorted(ids)
        _write(data)
        return public(record)


def update_credentials(account_id, credentials):
    """Replace stored credentials (a refreshed OAuth token). Public shape is unchanged."""
    with _lock:
        data = _read()
        record = next((r for r in data['accounts'] if r['id'] == account_id), None)
        if record is None:
            raise ValueError('No such connected account.')
        if not isinstance(credentials, dict) or not credentials:
            raise ValueError('Missing account credentials.')
        record['credentials'] = credentials
        _write(data)
        return public(record)


def remove(account_id):
    """Forget local credentials only; the account and its posts stay at the provider."""
    with _lock:
        data = _read()
        data['accounts'] = [r for r in data['accounts'] if r['id'] != account_id]
        _write(data)
        return {'removed': account_id}


def label(account_id):
    """``"@handle (Bluesky)"`` for an approval reason; never raises, even when locked."""
    try:
        with _lock:
            record = next((r for r in _read()['accounts'] if r['id'] == account_id), None)
    except ValueError:
        record = None
    if record is None:
        return 'a connected social account'
    return f"@{record['handle']} ({PROVIDERS[record['provider']]['label']})"


def grant_project_accounts(grants):
    """Add all new-project grants in one encrypted write, or change nothing.

    Resolve every account again under the vault lock; accounts may be removed or
    the vault locked between project preflight and agent creation.
    """
    with _lock:
        data = _read()
        records = {r['id']: r for r in data['accounts']}
        if any(account_id not in records for account_id in grants):
            raise ValueError('A selected social account is no longer connected.')
        for account_id, agent_ids in grants.items():
            record = records[account_id]
            record['agent_ids'] = sorted(set(record['agent_ids']) | {int(i) for i in agent_ids})
        _write(data)
        return [public(records[account_id]) for account_id in grants]
