"""Password-encrypted local wallet. Plaintext never enters settings or task history."""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import time
from datetime import date
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from . import config

_lock = threading.RLock()
_key: bytes | None = None
_key_path: str | None = None
_cvv: tuple[str, float] | None = None
MASK = '****************'
BILLING_FIELDS = ('name', 'email', 'phone', 'company', 'address1', 'address2', 'city', 'region', 'postal_code', 'country', 'shipping_name', 'shipping_address1', 'shipping_address2', 'shipping_city', 'shipping_region', 'shipping_postal_code', 'shipping_country')


def _path():
    return config.data_dir() / 'wallet.enc'


def _derive(password, salt):
    return base64.urlsafe_b64encode(Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password.encode()))


def _read():
    if _key is None or _key_path != str(_path()):
        raise ValueError('Wallet is locked. Unlock it in Settings → Wallet.')
    try:
        envelope = json.loads(_path().read_text())
        return json.loads(Fernet(_key).decrypt(envelope['data'].encode()))
    except (InvalidToken, KeyError, OSError, json.JSONDecodeError):
        raise ValueError('Wallet could not be opened.') from None


def _write(data, salt=None):
    if _key is None:
        raise ValueError('Wallet is locked.')
    path = _path()
    if salt is None:
        salt = json.loads(path.read_text())['salt']
    envelope = {'salt': salt, 'data': Fernet(_key).encrypt(json.dumps(data).encode()).decode()}
    fd, tmp = tempfile.mkstemp(prefix='.wallet-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(envelope, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def status():
    with _lock:
        exists = _path().exists()
        unlocked = _key is not None and _key_path == str(_path())
        if not exists or not unlocked:
            return {'exists': exists, 'locked': True, 'card_number': '', 'billing': {}, 'agent_ids': [], 'origins': []}
        data = _read()
        return {**data, 'exists': True, 'locked': False, 'card_number': MASK if data.get('card_number') else ''}


def unlock(password):
    global _key, _key_path, _cvv
    with _lock:
        _cvv = None
        if not _path().exists():
            if len(password) < 12:
                raise ValueError('Use a wallet password of at least 12 characters.')
            salt = os.urandom(16)
            _key = _derive(password, salt)
            _key_path = str(_path())
            try:
                _write({'card_number': '', 'expiry': '', 'billing': {}, 'agent_ids': [], 'origins': []}, base64.b64encode(salt).decode())
            except Exception:
                _key = None
                raise
        else:
            envelope = json.loads(_path().read_text())
            candidate = _derive(password, base64.b64decode(envelope['salt']))
            try:
                Fernet(candidate).decrypt(envelope['data'].encode())
            except InvalidToken:
                raise ValueError('Incorrect wallet password.') from None
            _key, _key_path = candidate, str(_path())
        return status()


def lock():
    global _key, _key_path, _cvv
    with _lock:
        _key, _key_path, _cvv = None, None, None
    return status()


def origin(value):
    parsed = urlsplit(value.strip())
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise ValueError('Allowed checkout sites must be HTTPS origins, such as https://shop.example.com.')
    return f'https://{parsed.netloc.lower()}'


def save(fields):
    with _lock:
        data = _read()
        if set(fields) - {'card_number', 'expiry', 'billing', 'origins'}:
            raise ValueError('Unsupported wallet field.')
        number = fields.get('card_number', MASK)
        if number != MASK:
            number = re.sub(r'[ -]', '', number)
            if not re.fullmatch(r'\d{12,19}', number):
                raise ValueError('Enter a valid card number.')
            digits = [int(c) for c in number[::-1]]
            if sum(n if i % 2 == 0 else n*2 - (9 if n >= 5 else 0) for i, n in enumerate(digits)) % 10:
                raise ValueError('Enter a valid card number.')
            data['card_number'] = number
        expiry = fields.get('expiry', data['expiry'])
        if not re.fullmatch(r'(0[1-9]|1[0-2])/\d{4}', expiry):
            raise ValueError('Expiry must be MM/YYYY.')
        month, year = map(int, expiry.split('/'))
        if (year, month) < (date.today().year, date.today().month):
            raise ValueError('This card has expired.')
        billing = fields.get('billing', data['billing'])
        if not isinstance(billing, dict) or set(billing) - set(BILLING_FIELDS) or any(not isinstance(v, str) or len(v) > 300 for v in billing.values()):
            raise ValueError('Invalid billing details.')
        if not billing.get('name') or not billing.get('address1') or not billing.get('country'):
            raise ValueError('Name, billing street address and country are required.')
        origins = fields.get('origins', data['origins'])
        if not isinstance(origins, list) or len(origins) > 50:
            raise ValueError('Use at most 50 checkout sites.')
        data.update(expiry=expiry, billing=billing, origins=list(dict.fromkeys(origin(v) for v in origins)))
        _write(data)
        return status()


def attach(agent_id, attached):
    with _lock:
        data = _read()
        if attached and not data.get('card_number'):
            raise ValueError('Save a card before attaching this wallet.')
        ids = set(data['agent_ids'])
        ids.add(agent_id) if attached else ids.discard(agent_id)
        data['agent_ids'] = sorted(ids)
        _write(data)
        return status()


def for_checkout(agent_id, site):
    with _lock:
        data = _read()
        if agent_id not in data['agent_ids']:
            raise ValueError('No wallet is attached to this agent.')
        if data.get('expiry'):
            month, year = map(int, data['expiry'].split('/'))
            if (year, month) < (date.today().year, date.today().month):
                raise ValueError('The attached card has expired. Update it in Settings → Wallet.')
        if origin(site) not in data['origins']:
            raise ValueError('This checkout site is not allowed. Add it in Settings → Wallet.')
        return data


def set_cvv(value):
    """Single-use checkout code: memory only, expires after ten minutes."""
    global _cvv
    with _lock:
        _read()
        if not re.fullmatch(r"\d{3,4}", value):
            raise ValueError('Enter a 3 or 4 digit security code.')
        _cvv = (value, time.monotonic() + 600)
        return {'ready': True}


def take_cvv(agent_id, site):
    global _cvv
    with _lock:
        for_checkout(agent_id, site)
        entry, _cvv = _cvv, None
        if entry is None or entry[1] < time.monotonic():
            raise ValueError('Enter a one-time security code in Settings → Wallet, then retry.')
        return entry[0]
