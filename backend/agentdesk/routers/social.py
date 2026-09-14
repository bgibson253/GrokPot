"""Connected social accounts (Settings → Connected Accounts). Responses never carry credentials."""
import asyncio
import html
import secrets
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .. import social_vault
from ..runtime import social_providers
from ..runtime import social_tools  # noqa: F401 - register the tool


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                response = await original(request)
                response.headers['Cache-Control'] = 'no-store'
                return response
            except RequestValidationError:
                raise HTTPException(422, 'Invalid connected-account request. Check the entered fields.') from None
        return handler


router = APIRouter(prefix='/api/social', tags=['social'], route_class=PrivateRoute)
_lock = asyncio.Lock()
#: X OAuth 2.0 sign-ins waiting for the browser to come back: state -> details.
_pending: dict[str, dict] = {}
PENDING_TTL = 600
CALLBACK_PATH = '/api/social/oauth/x/callback'


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Unlock(Body):
    password: SecretStr = Field(max_length=1024)


class Connect(Body):
    provider: Literal['x', 'bluesky', 'mastodon', 'linkedin', 'youtube']
    auth: Literal['token', 'app_password', 'oauth1', 'oauth2'] = 'token'
    instance: str = Field(default='', max_length=300)
    credentials: dict[str, SecretStr] = Field(default_factory=dict)
    agent_ids: list[int] = Field(default_factory=list, max_length=500)


class Grant(Body):
    enabled: bool


class OAuthStart(Body):
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: SecretStr = Field(default=SecretStr(''), max_length=1024)
    agent_ids: list[int] = Field(default_factory=list, max_length=500)


async def invoke(fn, *args, **kwargs):
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(503, 'Social vault storage is unavailable.') from None


def _prune():
    now = time.monotonic()
    for state in [s for s, p in _pending.items() if now - p['at'] > PENDING_TTL]:
        _pending.pop(state, None)


async def state():
    vault = await invoke(social_vault.status)
    _prune()
    providers = [{'id': pid, 'label': meta['label'], 'instance': meta['instance'], 'fixed_instance': meta['fixed_instance'],
                  'auths': list(social_providers.get(pid).auths), **social_providers.capabilities(pid)} for pid, meta in social_vault.PROVIDERS.items()]
    return {**vault, 'providers': providers, 'oauth_pending': bool(_pending)}


@router.get('')
async def get_state():
    return await state()


@router.post('/unlock')
async def unlock(payload: Unlock):
    await invoke(social_vault.unlock, payload.password.get_secret_value())
    return await state()


@router.post('/lock')
async def lock():
    await invoke(social_vault.lock)
    _pending.clear()
    return await state()


async def verify_and_store(provider_id, auth, instance, credentials, agent_ids):
    provider = social_providers.get(provider_id)
    try:
        identity = await provider.verify(instance, auth, credentials)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - network failures carry no secrets, but keep them short
        raise HTTPException(502, f'{provider.label} could not be reached ({type(exc).__name__}).') from None
    return await invoke(social_vault.add, provider_id, identity['handle'], instance, auth, credentials,
                        display_name=identity.get('display_name') or '', agent_ids=agent_ids, user_id=identity.get('user_id') or '')


@router.post('/accounts')
async def connect(payload: Connect):
    async with _lock:
        if (await invoke(social_vault.status))['locked']:
            raise HTTPException(409, 'Unlock the social vault first.')
        try:
            instance = social_vault.instance_url(payload.provider, payload.instance)
            credentials = social_providers.check_credentials(payload.provider, payload.auth,
                                                             {k: v.get_secret_value() for k, v in payload.credentials.items()})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if payload.auth == 'oauth2':
            raise HTTPException(400, 'Use Sign in with X for OAuth 2.0, or paste an access token / API keys.')
        return await verify_and_store(payload.provider, payload.auth, instance, credentials, payload.agent_ids)


@router.put('/accounts/{account_id}/agents/{agent_id}')
async def grant(account_id: str, agent_id: int, payload: Grant):
    return await invoke(social_vault.set_agent, account_id, agent_id, payload.enabled)


@router.delete('/accounts/{account_id}')
async def remove(account_id: str):
    async with _lock:
        await invoke(social_vault.get, account_id)
        social_providers.get('bluesky').forget(account_id)
        return await invoke(social_vault.remove, account_id)


@router.post('/oauth/x/start')
async def oauth_start(payload: OAuthStart, request: Request):
    """Begin X's OAuth 2.0 PKCE sign-in; the browser lands on :func:`oauth_callback`."""
    if (await invoke(social_vault.status))['locked']:
        raise HTTPException(409, 'Unlock the social vault first.')
    _prune()
    if len(_pending) >= 5:
        raise HTTPException(429, 'Finish or wait out the pending X sign-ins first.')
    provider = social_providers.get('x')
    state_token, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    redirect_uri = str(request.base_url).rstrip('/') + CALLBACK_PATH
    _pending[state_token] = {'client_id': payload.client_id.strip(), 'client_secret': payload.client_secret.get_secret_value(),
                             'verifier': verifier, 'redirect_uri': redirect_uri, 'agent_ids': payload.agent_ids, 'at': time.monotonic()}
    return {'url': provider.authorize_url(payload.client_id.strip(), redirect_uri, state_token, verifier), 'redirect_uri': redirect_uri}


def _page(title, body, ok):
    colour = '#1a7f37' if ok else '#b42318'
    return HTMLResponse(f'<!doctype html><meta charset="utf-8"><title>{html.escape(title)}</title>'
                        f'<body style="font-family:system-ui;margin:48px;max-width:560px"><h1 style="color:{colour}">{html.escape(title)}</h1>'
                        f'<p>{html.escape(body)}</p><p>You can close this tab and return to GrokPot.</p></body>', status_code=200 if ok else 400)


@router.get('/oauth/x/callback', response_class=HTMLResponse)
async def oauth_callback(state: str = '', code: str = '', error: str = '', error_description: str = ''):
    _prune()
    pending = _pending.pop(state, None) if state else None
    if pending is None:
        return _page('X sign-in expired', 'Start the sign-in again from Settings → Connected Accounts.', False)
    if error or not code:
        return _page('X sign-in was not completed', error_description or error or 'X returned no authorization code.', False)
    provider = social_providers.get('x')
    instance = social_vault.PROVIDERS['x']['instance']
    try:
        credentials = await provider.exchange_code(instance, pending['client_id'], pending['client_secret'], code, pending['redirect_uri'], pending['verifier'])
        record = await verify_and_store('x', 'oauth2', instance, credentials, pending['agent_ids'])
    except HTTPException as exc:
        return _page('X sign-in failed', str(exc.detail), False)
    except ValueError as exc:
        return _page('X sign-in failed', str(exc), False)
    except Exception as exc:  # noqa: BLE001
        return _page('X sign-in failed', f'X could not be reached ({type(exc).__name__}).', False)
    return _page(f"Connected @{record['handle']}", 'The account is now available to the agents you enabled in Settings → Connected Accounts.', True)
