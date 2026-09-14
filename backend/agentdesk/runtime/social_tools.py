"""The ``social_account`` tool: act through connected social accounts, never see tokens.

Reads (``list_accounts``, ``read_timeline``, ``read_mentions``) run straight away.
``post``, ``reply`` and ``delete_post`` are public and irreversible, so
:mod:`agentdesk.runtime.approvals` always stops them for the user first — the gate sits
in ``tools.execute`` before this handler runs, in every approval mode.
"""
import asyncio
import json

import httpx

from .. import social_vault
from . import social_providers, toolkit

ACTIONS = ('list_accounts', 'read_timeline', 'read_mentions', 'post', 'reply', 'delete_post')


def _public(record):
    return {'account_id': record['id'], 'provider': record['provider'], 'handle': record['handle'],
            'display_name': record['display_name'], 'instance': record['instance'],
            **social_providers.capabilities(record['provider'])}


async def social_account(ctx, args):
    provider = None
    try:
        action = str(args.get('action') or '').strip()
        if action not in ACTIONS:
            raise ValueError('Use list_accounts, read_timeline, read_mentions, post, reply or delete_post.')
        if action == 'list_accounts':
            state = await asyncio.to_thread(social_vault.status)
            if state['locked']:
                raise ValueError('The social vault is locked. Unlock it in Settings → Connected Accounts.')
            return json.dumps([_public(r) for r in state['accounts'] if ctx.agent_id in r['agent_ids']])
        record = await asyncio.to_thread(social_vault.get, str(args.get('account_id') or ''), ctx.agent_id)
        provider = social_providers.get(record['provider'])
        social_providers.require_action(record['provider'], action)
        if action == 'read_timeline':
            return json.dumps(await provider.timeline(record, args.get('limit')))
        if action == 'read_mentions':
            return json.dumps(await provider.mentions(record, args.get('limit')))
        post_id = str(args.get('post_id') or '').strip()
        if action == 'delete_post':
            if not post_id:
                raise ValueError('Supply the post_id to delete.')
            await provider.delete_post(record, post_id)
            return json.dumps({'deleted': post_id, 'account': _public(record)})
        if action == 'reply' and not post_id:
            raise ValueError('Supply the post_id to reply to.')
        posted = await provider.post(record, args.get('text'), reply_to=post_id if action == 'reply' else None)
        return json.dumps({'posted': posted, 'account': _public(record)})
    except ValueError as exc:
        return f'[error] {exc}'
    except httpx.HTTPError as exc:
        label = provider.label if provider else 'The provider'
        return f'[error] {label} request failed ({type(exc).__name__}). Check the network and retry.'


toolkit.register({
    'name': 'social_account',
    'description': 'Act through social accounts connected in Settings → Connected Accounts (X, Bluesky, Mastodon, LinkedIn, YouTube) that are enabled for you. list_accounts shows supported actions and limitations; only use actions listed for the provider. YouTube read_timeline returns channel comments. read_timeline and read_mentions return recent posts; post, reply and delete_post are public, irreversible actions that always wait for the user’s approval before running. Credentials are never returned.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': list(ACTIONS)},
        'account_id': {'type': 'string', 'description': 'Connected account id from list_accounts; required except for list_accounts.'},
        'text': {'type': 'string', 'description': 'The post or reply text (post, reply).'},
        'post_id': {'type': 'string', 'description': 'The post to reply to or delete: an X tweet id, a Bluesky at:// URI, a Mastodon status id, a LinkedIn post URN, or a YouTube comment id, as returned by reads or posting.'},
        'limit': {'type': 'integer', 'description': 'How many recent posts to read (default 20).'},
    }, 'required': ['action']},
}, social_account, group='messaging')
