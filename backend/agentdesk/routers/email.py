"""Email-account setup and jobs. All HTTP responses exclude passwords."""
import asyncio
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .. import config, db, store, email_vault
from ..events import bus
from ..providers import registry
from ..providers.base import ProviderError
from ..runtime import agent_runner, browser, tools
from ..runtime import email_tools  # noqa: F401 - register the tool
from ..runtime.inbox import publish_state


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def handler(request):
            try:
                response = await original(request)
                response.headers['Cache-Control'] = 'no-store'
                return response
            except RequestValidationError:
                raise HTTPException(422, 'Invalid email request. Check the entered fields.') from None
        return handler


router = APIRouter(prefix='/api/email', tags=['email'], route_class=PrivateRoute)
_jobs_lock = asyncio.Lock()
PROMPT = email_tools.CREATION_PROMPT


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Unlock(Body):
    password: SecretStr = Field(max_length=1024)


class Setup(Body):
    model: str = Field(default='default', max_length=300)


class Signup(Body):
    provider: Literal['proton', 'gmail']
    username: str = Field(default='', max_length=100)
    shared: bool = True
    # Backward-compatible optional details from older clients. They are never invented;
    # autonomous signup reports a blocker if mandatory details are unavailable.
    profile: dict[str, str] = Field(default_factory=dict)


class ImportedLogin(Body):
    email: str = Field(min_length=3, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)
    login_url: str = Field(min_length=8, max_length=2048)
    shared: bool = True
    agent_id: int | None = Field(default=None, gt=0)


class Sharing(Body):
    shared: bool


async def invoke(fn, *args, **kwargs):
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception:
        raise HTTPException(503, 'Email vault storage is unavailable.') from None


async def get_agent():
    agent_id = config.get_settings().email_agent_id
    return await db.run_db(store.get_agent, agent_id) if agent_id else None


@router.get('')
async def state():
    agent = await get_agent()
    vault = await invoke(email_vault.status)
    tasks = await db.run_db(store.list_tasks, agent['id']) if agent else []
    by_id = {t['id']: t for t in tasks}
    for row in vault['accounts']:
        row['task_status'] = by_id.get(row['task_id'], {}).get('status')
    # Only a verified signup is an account. Drafts, checkpoints and refusals are
    # unfinished attempts and are listed separately so they never read as created.
    accounts = [r for r in vault['accounts'] if r['status'] == 'ready']
    signups = [r for r in vault['accounts'] if r['status'] != 'ready']
    return {**vault, 'accounts': accounts, 'signups': signups,
            'agent': {**agent, **registry.describe_model(agent)} if agent else None,
            'busy': any(t['status'] in ('queued', 'running', 'blocked') for t in tasks)}


@router.post('/unlock')
async def unlock(payload: Unlock):
    await invoke(email_vault.unlock, payload.password.get_secret_value())
    return await state()


@router.post('/lock')
async def lock():
    await invoke(email_vault.lock)
    agent_id = config.get_settings().email_agent_id
    if agent_id:
        await browser.cleanup(-agent_id)
    return await state()


@router.post('/agent')
async def setup(payload: Setup):
    async with _jobs_lock:
        if payload.model not in ('default', 'auto', ''):
            try:
                registry.resolve_spec(payload.model)
            except ProviderError as exc:
                raise HTTPException(400, str(exc)) from None
        agent = await get_agent()
        if agent is None:
            agent = await db.run_db(store.create_agent, name='Email Creator', role='Create email accounts',
                                    system_prompt=PROMPT, model=payload.model)
            config.update_settings({'email_agent_id': agent['id']})
        bus.publish('agent', agent=agent)
        await publish_state()
        return await state()


async def available_agent():
    agent = await get_agent()
    if agent is None:
        raise HTTPException(409, 'Set up the email agent first.')
    if agent.get('paused'):
        raise HTTPException(409, 'Resume the email agent before starting a signup.')
    tasks = await db.run_db(store.list_tasks, agent['id'])
    if any(t['status'] in ('queued', 'running', 'blocked') for t in tasks):
        raise HTTPException(409, 'The email agent already has an active task.')
    names = {t['name'] for t in tools.tools_for(agent)}
    if not {'browser', 'email_account'}.issubset(names):
        raise HTTPException(409, 'Enable browser and email_account in this agent’s tools and Settings.')
    browser_state = await browser.status()
    if not browser_state['available']:
        raise HTTPException(409, browser_state.get('reason') or 'Install the GrokPot browser in Settings.')
    return agent


PROFILE_LABELS = {'first_name': 'first name', 'last_name': 'last name', 'birthday': 'birthday (YYYY-MM-DD)', 'gender': 'gender'}


async def enqueue(agent, record, resume=False):
    provider = email_vault.PROVIDERS[record['provider']]
    details = email_vault.get(record['id']).get('profile') or {}
    supplied = ', '.join(f"{PROFILE_LABELS[k]}: {v}" for k, v in details.items() if k in PROFILE_LABELS)
    instructions = (f"{'Continue' if resume else 'Create'} this one email account: {record['username']}. "
                    f"Saved account id: {record['id']}. Provider signup: {provider['signup']}. "
                    'Follow the built-in Gmail/Proton guidance in your current Emails workflow. '
                    'Use email_account fill for the saved password. '
                    'The signup browser runs in the background (no window opens) and may already contain progress; inspect it first on Continue. '
                    'Complete signup autonomously; do not request user input or browser assistance. '
                    'Try the saved preferred username first. If the provider says it is taken, call email_account rename without a username to append a numeric suffix, then fill the new saved address and retry. '
                    + (f'User-supplied details the provider requires (use exactly these, invent nothing else): {supplied}. '
                       if supplied else 'No personal details were supplied: skip optional fields; if the provider requires unavailable identity or contact details, call email_account blocked with that reason. ')
                    + 'Mark complete only after the open inbox shows the current saved address; record CAPTCHA, phone, email-code, QR, 2FA, rate-limit and provider-refusal blockers with email_account blocked and the exact reason. Do not request user participation.')
    try:
        task = await agent_runner.start_task(agent['id'], f"{'Continue' if resume else 'Create'} {record['provider']} email", instructions)
    except ValueError as exc:
        raise HTTPException(409, f'Signup saved but could not start: {exc}. Use Continue to retry.') from None
    await invoke(email_vault.update, record['id'], task_id=task['id'])
    return {'account_id': record['id'], 'task_id': task['id']}


@router.post('/accounts')
async def create(payload: Signup):
    async with _jobs_lock:
        agent = await available_agent()
        # Only active tasks block creation; retain older drafts for explicit retry.
        vault = await invoke(email_vault.status)
        if vault['locked']:
            raise HTTPException(409, 'Unlock the email vault first.')
        # Try the preferred name exactly as supplied. A local or provider collision gets
        # numeric suffixes; no request means a long random name.
        if payload.username.strip():
            desired = await invoke(email_vault.username, payload.provider, payload.username)
        else:
            desired = await invoke(email_vault.generated, payload.provider)
        saved = {r['username'] for r in vault['accounts']}
        for _ in range(20):
            if desired not in saved:
                break
            desired = await invoke(email_vault.extend, payload.provider, desired, 4, True)
        else:
            raise HTTPException(409, 'Could not choose a distinct saved username. Try again.')
        record = await invoke(email_vault.create, payload.provider, desired, payload.shared, payload.profile)
        await browser.cleanup(-agent['id'])
        return await enqueue(agent, record)


@router.post('/logins')
async def add_login(payload: ImportedLogin):
    """Save an existing account without exposing its password or running the signup agent."""
    async with _jobs_lock:
        vault = await invoke(email_vault.status)
        if vault['locked']:
            raise HTTPException(409, 'Unlock the email vault first.')
        if payload.agent_id is not None and await db.run_db(store.get_agent, payload.agent_id) is None:
            raise HTTPException(404, 'No such agent.')
        return await invoke(email_vault.import_login, payload.email,
                            payload.password.get_secret_value(), payload.login_url, payload.shared,
                            [payload.agent_id] if payload.agent_id is not None else [])


@router.post('/accounts/{account_id}/continue')
async def resume(account_id: str):
    async with _jobs_lock:
        agent = await available_agent()
        record = await invoke(email_vault.get, account_id)
        if record['status'] == 'ready':
            raise HTTPException(409, 'This account is already complete.')
        return await enqueue(agent, record, resume=True)


@router.put('/accounts/{account_id}/sharing')
async def share(account_id: str, payload: Sharing):
    return await invoke(email_vault.update, account_id, shared=payload.shared)


@router.delete('/accounts/{account_id}')
async def remove(account_id: str):
    async with _jobs_lock:
        current = await state()
        if current['busy']:
            raise HTTPException(409, 'Stop the email agent before removing saved credentials.')
        await invoke(email_vault.get, account_id)
        result = await invoke(email_vault.remove, account_id)
        if current['agent']:
            await browser.cleanup(-current['agent']['id'])
        return result
