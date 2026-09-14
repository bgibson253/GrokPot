"""Local email logins, encrypted at rest. Public records never include passwords."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from . import config
from .wallet import _derive

PROVIDERS = {
    # ``origins``: pages credentials may be filled on. ``frame_origins``: iframes inside
    # those pages that host the real inputs (Proton's username challenge frame).
    'proton': {'domain': 'proton.me', 'signup': 'https://account.proton.me/mail/signup?plan=free',
               'origins': {'https://account.proton.me'}, 'frame_origins': {'https://account-api.proton.me'},
               'mail_origin': 'https://mail.proton.me'},
    'gmail': {'domain': 'gmail.com', 'signup': 'https://accounts.google.com/signup',
              'origins': {'https://accounts.google.com'}, 'frame_origins': set(),
              'mail_origin': 'https://mail.google.com'},
}
#: Signup states. Only ``ready`` is an account; everything else is an unfinished attempt.
STATUSES = ('draft', 'blocked', 'needs_user', 'ready')
PROFILE_FIELDS = ('first_name', 'last_name', 'birthday', 'gender')
# Provider local-part limits (Gmail 6–30, Proton up to 40).
LIMITS = {'proton': 40, 'gmail': 30}
_ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789'
_lock = threading.RLock()
_key: bytes | None = None
_key_path: str | None = None


def _path():
    return config.data_dir() / 'email-accounts.enc'


def _read():
    if _key is None or _key_path != str(_path()):
        raise ValueError('Email vault is locked. Unlock it in the Emails tab.')
    try:
        return json.loads(Fernet(_key).decrypt(json.loads(_path().read_text())['data'].encode()))
    except (InvalidToken, KeyError, OSError, json.JSONDecodeError):
        raise ValueError('Email vault could not be opened.') from None


def _write(data, salt=None):
    if _key is None:
        raise ValueError('Email vault is locked.')
    path = _path()
    if salt is None:
        salt = json.loads(path.read_text())['salt']
    envelope = {'salt': salt, 'data': Fernet(_key).encrypt(json.dumps(data).encode()).decode()}
    fd, tmp = tempfile.mkstemp(prefix='.email-', dir=path.parent)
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
    row = {k: record[k] for k in ('id', 'provider', 'username', 'status', 'shared', 'created_at', 'task_id')}
    # Older vaults predate per-agent grants. Missing means no explicit grants;
    # their existing `shared` flag keeps its original all-agents behaviour.
    row['agent_ids'] = sorted({int(i) for i in record.get('agent_ids', [])})
    row['blocker'] = str(record.get('blocker') or '')
    row['has_profile'] = bool(record.get('profile'))
    row['provider_label'] = str(record.get('provider_label') or '')
    row['login_url'] = str(record.get('login_url') or '')
    row['imported'] = bool(record.get('imported'))
    return row


def profile(value):
    """Validate user-supplied signup details (name, birthday, gender); never invented."""
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - set(PROFILE_FIELDS):
        raise ValueError('Profile may only contain first_name, last_name, birthday and gender.')
    cleaned = {}
    for key, raw in value.items():
        text = ' '.join(str(raw or '').split())
        if len(text) > 60:
            raise ValueError('Profile values must be 60 characters or fewer.')
        if key == 'birthday' and text and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
            raise ValueError('Enter the birthday as YYYY-MM-DD.')
        if text:
            cleaned[key] = text
    return cleaned


def random_birthday(min_age=19, max_age=55):
    """A random date of birth that is comfortably over 18 today.

    Gmail signup rejects under-18 accounts, so a generated address needs a plausible
    adult birthday when the user did not supply one.
    """
    today = datetime.now(timezone.utc).date()
    year = today.year - secrets.randbelow(max_age - min_age + 1) - min_age
    month = secrets.randbelow(12) + 1
    day = secrets.randbelow(28) + 1
    return f'{year:04d}-{month:02d}-{day:02d}'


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


def username(provider, value):
    if provider not in PROVIDERS:
        raise ValueError('Choose Proton or Gmail.')
    value = value.strip().lower()
    domain = PROVIDERS[provider]['domain']
    local, sep, host = value.partition('@')
    if (sep and host != domain) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{2,63}', local):
        raise ValueError(f'Enter a username or an address ending in @{domain}.')
    return f'{local}@{domain}'


def extend(provider, current, length=3, digits=False):
    """Append random characters to an address's local part, staying within the provider limit.

    Every call adds more, so repeated collisions keep producing longer, distinct candidates
    that still start with the requested name.
    """
    if provider not in PROVIDERS:
        raise ValueError('Choose Proton or Gmail.')
    local = current.strip().lower().split('@')[0][:LIMITS[provider] - length]
    alphabet = '0123456789' if digits else _ALPHABET
    return username(provider, local + ''.join(secrets.choice(alphabet) for _ in range(length)))


def generated(provider):
    """A long random address (23 characters) that is very unlikely to be taken."""
    return extend(provider, 'agent', 18)


def email_address(value):
    """Normalize a manually supplied address without restricting its provider."""
    value = str(value or '').strip()
    if len(value) > 320 or value.count('@') != 1 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError('Enter a valid email address.')
    local, domain = value.rsplit('@', 1)
    if not local or len(local.encode('utf-8')) > 64 or local.startswith('.') or local.endswith('.') or '..' in local:
        raise ValueError('Enter a valid email address.')
    try:
        ascii_domain = domain.rstrip('.').encode('idna').decode('ascii').lower()
    except UnicodeError:
        raise ValueError('Enter a valid email address.') from None
    labels = ascii_domain.split('.')
    if (len(ascii_domain) > 253 or len(labels) < 2 or
            any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)):
        raise ValueError('Enter a valid email address.')
    return f'{local}@{ascii_domain}'


def login_site(value):
    """Return the HTTPS origin on which an imported password may be filled."""
    try:
        parsed = urlsplit(str(value or '').strip())
        port = parsed.port
    except ValueError:
        raise ValueError('Enter a valid HTTPS provider website.') from None
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or
            port not in (None, 443) or parsed.query or parsed.fragment):
        raise ValueError('Enter an HTTPS provider website without a login, query or fragment.')
    try:
        host = parsed.hostname.encode('idna').decode('ascii').lower()
    except UnicodeError:
        raise ValueError('Enter a valid HTTPS provider website.') from None
    return f'https://{host}'


def create(provider, desired, shared=True, details=None):
    with _lock:
        data = _read()
        address = username(provider, desired)
        if any(r['username'] == address for r in data['accounts']):
            raise ValueError('This address already has a saved signup. Continue that signup instead.')
        details = profile(details)
        if provider == 'gmail' and not details.get('birthday'):
            details['birthday'] = random_birthday()
        record = {'id': secrets.token_hex(12), 'provider': provider, 'username': address,
                  'password': secrets.token_urlsafe(24) + 'aA1!', 'status': 'draft', 'blocker': '',
                  'profile': details, 'shared': shared,
                  'created_at': datetime.now(timezone.utc).isoformat(), 'task_id': None}
        data['accounts'].append(record)
        _write(data)
        return public(record)


def import_login(address, password, site, shared=True, agent_ids=()):
    """Encrypt an existing provider login as a ready account."""
    with _lock:
        data = _read()
        address = email_address(address)
        site = login_site(site)
        if not isinstance(password, str) or not password or len(password) > 1024:
            raise ValueError('Enter the account password (up to 1024 characters).')
        if any(r['username'].casefold() == address.casefold() for r in data['accounts']):
            raise ValueError('This email address is already saved.')
        host = urlsplit(site).hostname or site
        record = {'id': secrets.token_hex(12), 'provider': 'custom', 'provider_label': host,
                  'login_url': site, 'username': address, 'password': password,
                  'status': 'ready', 'blocker': '', 'profile': {}, 'shared': bool(shared),
                  'agent_ids': sorted({int(i) for i in agent_ids}),
                  'imported': True, 'created_at': datetime.now(timezone.utc).isoformat(),
                  'task_id': None}
        data['accounts'].append(record)
        _write(data)
        return public(record)


def get(account_id, agent_id=None):
    with _lock:
        record = next((r for r in _read()['accounts'] if r['id'] == account_id), None)
        if record is None:
            raise ValueError('No such saved email account.')
        if agent_id is not None and agent_id != config.get_settings().email_agent_id:
            granted = int(agent_id) in {int(i) for i in record.get('agent_ids', [])}
            if record['status'] != 'ready' or (not record['shared'] and not granted):
                raise ValueError('This account is not shared and is not available to this agent.')
        return record


def update(account_id, **fields):
    with _lock:
        data = _read()
        record = next((r for r in data['accounts'] if r['id'] == account_id), None)
        if record is None:
            raise ValueError('No such saved email account.')
        if set(fields) - {'username', 'status', 'shared', 'task_id', 'blocker'}:
            raise ValueError('Unsupported account field.')
        if 'status' in fields and fields['status'] not in STATUSES:
            raise ValueError('Unsupported signup status.')
        if fields.get('status') == 'ready':
            fields['blocker'] = ''
        if 'username' in fields:
            if record['status'] == 'ready':
                raise ValueError('A completed account cannot be renamed.')
            fields['username'] = username(record['provider'], fields['username'])
            if any(r['id'] != account_id and r['username'] == fields['username'] for r in data['accounts']):
                raise ValueError('That address is already saved.')
        record.update(fields)
        _write(data)
        return public(record)


def remove(account_id):
    """Remove local credentials only; never delete an account at the provider."""
    with _lock:
        data = _read()
        data['accounts'] = [r for r in data['accounts'] if r['id'] != account_id]
        _write(data)
        return {'removed': account_id}
