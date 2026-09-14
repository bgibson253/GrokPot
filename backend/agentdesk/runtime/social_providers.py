"""Thin async clients for the providers behind the ``social_account`` tool.

One interface with explicit per-provider capabilities, each talking to
the provider's documented public HTTP API through the project's existing ``httpx``
dependency. Providers implement only their supported calls on a vault record:

    verify(instance, auth, credentials) -> {"handle", "display_name", "user_id"}
    timeline(account, limit) / mentions(account, limit) -> [post, ...]
    post(account, text, reply_to=None) -> post
    delete_post(account, post_id) -> None

and every post is normalised to ``{"id", "author", "handle", "text", "created_at",
"url", "reply_to"}`` so agents see one shape whatever the network.

Why no client library: tweepy (MIT), atproto (MIT) and Mastodon.py (MIT) are all
maintained, but each is a synchronous ``requests``-style SDK (tweepy's async client
needs aiohttp; Mastodon.py needs libmagic; atproto is a large pre-1.0 generated SDK) —
three dependency trees for six endpoints apiece, in an async backend that already ships
httpx. The endpoints below are the providers' documented REST/XRPC calls.

Tests inject ``transport`` (an ``httpx.MockTransport``); nothing here ever logs or
returns a credential.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from .. import social_vault

TIMEOUT = 30.0
MAX_TEXT = 5000
#: Tests set this to an ``httpx.MockTransport``; ``None`` is the real network.
transport: httpx.AsyncBaseTransport | None = None
USER_AGENT = 'GrokPot/0.5 (+https://github.com/agentdesk)'


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, transport=transport, headers={'User-Agent': USER_AGENT})


def _limit(value: Any, floor: int = 1, ceiling: int = 50) -> int:
    try:
        return max(floor, min(ceiling, int(value or 20)))
    except (TypeError, ValueError):
        return 20


def _text(value: Any) -> str:
    text = str(value or '').strip()
    if not text:
        raise ValueError('Supply the text to post.')
    if len(text) > MAX_TEXT:
        raise ValueError(f'Text is longer than {MAX_TEXT} characters.')
    return text


_TAG_RE = re.compile(r'<[^>]+>')


def _strip_html(value: str) -> str:
    value = re.sub(r'</p>\s*<p>', '\n\n', value or '')
    value = re.sub(r'<br\s*/?>', '\n', value)
    return html.unescape(_TAG_RE.sub('', value)).strip()


def _post(id, author, handle, text, created_at, url, reply_to=None) -> dict[str, Any]:
    return {'id': str(id or ''), 'author': str(author or ''), 'handle': str(handle or ''), 'text': str(text or ''),
            'created_at': str(created_at or ''), 'url': str(url or ''), 'reply_to': str(reply_to) if reply_to else None}


def _failure(label: str, response: httpx.Response) -> ValueError:
    """A short provider error without echoing request headers."""
    if response.status_code in (401, 403):
        hint = ' Check the account credentials, scopes and API access tier in Settings → Connected Accounts.'
    elif response.status_code == 429:
        hint = ' Rate limit reached; wait before retrying.'
    else:
        hint = ''
    return ValueError(f'{label} returned HTTP {response.status_code}.{hint}')


async def _json(response: httpx.Response, label: str) -> Any:
    if response.status_code >= 400:
        raise _failure(label, response)
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        raise ValueError(f'{label} returned an unreadable response.') from None


# --------------------------------------------------------------------------- #
# Mastodon — https://docs.joinmastodon.org/methods/
# --------------------------------------------------------------------------- #


class Mastodon:
    id = 'mastodon'
    label = 'Mastodon'
    auths = ('token',)
    required = {'token': ('access_token',)}

    @staticmethod
    def _headers(credentials):
        return {'Authorization': f"Bearer {credentials['access_token']}"}

    @staticmethod
    def _status(instance, item) -> dict[str, Any]:
        account = item.get('account') or {}
        return _post(item.get('id'), account.get('display_name') or account.get('acct'), account.get('acct'),
                     _strip_html(item.get('content') or ''), item.get('created_at'),
                     item.get('url') or f"{instance}/@{account.get('acct')}/{item.get('id')}", item.get('in_reply_to_id'))

    async def verify(self, instance, auth, credentials):
        async with client() as http:
            data = await _json(await http.get(f'{instance}/api/v1/accounts/verify_credentials', headers=self._headers(credentials)), self.label)
        return {'handle': data.get('acct') or data.get('username'), 'display_name': data.get('display_name') or '', 'user_id': str(data.get('id') or '')}

    async def timeline(self, account, limit):
        async with client() as http:
            data = await _json(await http.get(f"{account['instance']}/api/v1/timelines/home", params={'limit': _limit(limit, 1, 40)},
                                              headers=self._headers(account['credentials'])), self.label)
        return [self._status(account['instance'], item) for item in data]

    async def mentions(self, account, limit):
        async with client() as http:
            data = await _json(await http.get(f"{account['instance']}/api/v1/notifications", params={'types[]': 'mention', 'limit': _limit(limit, 1, 30)},
                                              headers=self._headers(account['credentials'])), self.label)
        return [self._status(account['instance'], item['status']) for item in data if item.get('status')]

    async def post(self, account, text, reply_to=None):
        body = {'status': _text(text)}
        if reply_to:
            body['in_reply_to_id'] = str(reply_to)
        async with client() as http:
            data = await _json(await http.post(f"{account['instance']}/api/v1/statuses", json=body, headers=self._headers(account['credentials'])), self.label)
        return self._status(account['instance'], data)

    async def delete_post(self, account, post_id):
        async with client() as http:
            await _json(await http.delete(f"{account['instance']}/api/v1/statuses/{quote(str(post_id), safe='')}", headers=self._headers(account['credentials'])), self.label)


# --------------------------------------------------------------------------- #
# Bluesky — https://docs.bsky.app/docs/api/ (XRPC on the account's PDS)
# --------------------------------------------------------------------------- #


class Bluesky:
    id = 'bluesky'
    label = 'Bluesky'
    auths = ('app_password',)
    required = {'app_password': ('identifier', 'app_password')}
    COLLECTION = 'app.bsky.feed.post'
    SESSION_TTL = 100 * 60  # access tokens last about two hours

    def __init__(self):
        self._sessions: dict[str, dict[str, Any]] = {}

    async def _login(self, http, instance, credentials):
        data = await _json(await http.post(f'{instance}/xrpc/com.atproto.server.createSession',
                                           json={'identifier': credentials['identifier'], 'password': credentials['app_password']}), self.label)
        return {'jwt': data['accessJwt'], 'did': data['did'], 'handle': data.get('handle') or credentials['identifier'], 'at': time.monotonic()}

    async def _session(self, http, account, fresh=False):
        cached = self._sessions.get(account['id'])
        if cached is None or fresh or time.monotonic() - cached['at'] > self.SESSION_TTL:
            cached = await self._login(http, account['instance'], account['credentials'])
            self._sessions[account['id']] = cached
        return cached

    def forget(self, account_id):
        self._sessions.pop(account_id, None)

    async def _call(self, account, method, path, **kwargs):
        """One XRPC call; a session that expired early is renewed once."""
        async with client() as http:
            for attempt in (0, 1):
                session = await self._session(http, account, fresh=attempt == 1)
                headers = {'Authorization': f"Bearer {session['jwt']}"}
                response = await http.request(method, f"{account['instance']}/xrpc/{path}", headers=headers, **kwargs)
                if response.status_code == 401 and attempt == 0:
                    continue
                return session, await _json(response, self.label)
        raise ValueError('Bluesky session could not be renewed.')  # pragma: no cover - the loop returns

    @staticmethod
    def _url(handle, uri):
        return f"https://bsky.app/profile/{handle}/post/{str(uri).rsplit('/', 1)[-1]}"

    def _view(self, item) -> dict[str, Any]:
        author = item.get('author') or {}
        record = item.get('record') or {}
        reply = (record.get('reply') or {}).get('parent') or {}
        return _post(item.get('uri'), author.get('displayName') or author.get('handle'), author.get('handle'), record.get('text'),
                     record.get('createdAt') or item.get('indexedAt'), self._url(author.get('handle'), item.get('uri')), reply.get('uri'))

    async def verify(self, instance, auth, credentials):
        async with client() as http:
            session = await self._login(http, instance, credentials)
            profile = await _json(await http.get(f'{instance}/xrpc/app.bsky.actor.getProfile', params={'actor': session['did']},
                                                 headers={'Authorization': f"Bearer {session['jwt']}"}), self.label)
        return {'handle': session['handle'], 'display_name': profile.get('displayName') or '', 'user_id': session['did']}

    async def timeline(self, account, limit):
        _session, data = await self._call(account, 'GET', 'app.bsky.feed.getTimeline', params={'limit': _limit(limit, 1, 100)})
        return [self._view(item['post']) for item in data.get('feed') or [] if item.get('post')]

    async def mentions(self, account, limit):
        _session, data = await self._call(account, 'GET', 'app.bsky.notification.listNotifications', params={'limit': _limit(limit, 1, 100)})
        out = []
        for item in data.get('notifications') or []:
            if item.get('reason') in ('mention', 'reply', 'quote'):
                out.append(self._view(item))
        return out

    async def post(self, account, text, reply_to=None):
        record: dict[str, Any] = {'$type': self.COLLECTION, 'text': _text(text), 'createdAt': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}
        if reply_to:
            _session, parents = await self._call(account, 'GET', 'app.bsky.feed.getPosts', params={'uris': str(reply_to)})
            posts = parents.get('posts') or []
            if not posts:
                raise ValueError('The post to reply to was not found.')
            parent = {'uri': posts[0]['uri'], 'cid': posts[0]['cid']}
            root = ((posts[0].get('record') or {}).get('reply') or {}).get('root') or parent
            record['reply'] = {'root': {'uri': root['uri'], 'cid': root['cid']}, 'parent': parent}
        session, data = await self._call(account, 'POST', 'com.atproto.repo.createRecord',
                                         json={'repo': account['user_id'] or account['credentials']['identifier'], 'collection': self.COLLECTION, 'record': record})
        return _post(data.get('uri'), account['display_name'] or session['handle'], session['handle'], record['text'], record['createdAt'],
                     self._url(session['handle'], data.get('uri')), reply_to)

    async def delete_post(self, account, post_id):
        uri = str(post_id or '')
        did = account['user_id']
        if not uri.startswith(f'at://{did}/{self.COLLECTION}/'):
            raise ValueError('Only this account’s own posts (an at:// URI from read_timeline or post) can be deleted.')
        await self._call(account, 'POST', 'com.atproto.repo.deleteRecord',
                         json={'repo': did, 'collection': self.COLLECTION, 'rkey': uri.rsplit('/', 1)[-1]})


# --------------------------------------------------------------------------- #
# X (Twitter) — https://docs.x.com/x-api/ (v2, OAuth 2.0 user context or OAuth 1.0a)
# --------------------------------------------------------------------------- #


def _pct(value: Any) -> str:
    return quote(str(value), safe='-._~')


def oauth1_header(method: str, url: str, params: dict[str, Any], credentials: dict[str, str]) -> str:
    """RFC 5849 HMAC-SHA1 ``Authorization`` header (X API keys / OAuth 1.0a user context)."""
    oauth = {
        'oauth_consumer_key': credentials['api_key'], 'oauth_nonce': secrets.token_hex(16),
        'oauth_signature_method': 'HMAC-SHA1', 'oauth_timestamp': str(int(time.time())),
        'oauth_token': credentials['access_token'], 'oauth_version': '1.0',
    }
    pairs = sorted((_pct(k), _pct(v)) for k, v in {**params, **oauth}.items())
    base = '&'.join([method.upper(), _pct(url), _pct('&'.join(f'{k}={v}' for k, v in pairs))])
    key = f"{_pct(credentials['api_secret'])}&{_pct(credentials['access_token_secret'])}"
    oauth['oauth_signature'] = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return 'OAuth ' + ', '.join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(oauth.items()))


class X:
    id = 'x'
    label = 'X'
    auths = ('oauth2', 'oauth1', 'token')
    required = {
        'oauth2': ('access_token', 'refresh_token', 'client_id'),
        'oauth1': ('api_key', 'api_secret', 'access_token', 'access_token_secret'),
        'token': ('access_token',),
    }
    AUTHORIZE = 'https://x.com/i/oauth2/authorize'
    SCOPES = 'tweet.read tweet.write users.read offline.access'
    FIELDS = {'tweet.fields': 'created_at,author_id,in_reply_to_user_id,referenced_tweets', 'expansions': 'author_id', 'user.fields': 'username,name'}

    @staticmethod
    def _sign(auth, credentials, method, url, params=None) -> dict[str, str]:
        if auth == 'oauth1':
            return {'Authorization': oauth1_header(method, url, params or {}, credentials)}
        return {'Authorization': f"Bearer {credentials['access_token']}"}

    async def _headers(self, account, method, url, params=None) -> dict[str, str]:
        credentials = await self._refreshed(account) if account['auth'] == 'oauth2' else account['credentials']
        return self._sign(account['auth'], credentials, method, url, params)

    def __init__(self):
        #: X rotates refresh tokens (each is single-use), so concurrent callers must not
        #: both refresh: the second waits, re-reads the vault and finds the fresh token.
        self._refresh_lock = asyncio.Lock()

    @staticmethod
    def _stale(credentials) -> bool:
        expires_at = float(credentials.get('expires_at') or 0)
        return bool(credentials.get('refresh_token')) and bool(expires_at) and expires_at - 60 <= time.time()

    async def _refreshed(self, account) -> dict[str, str]:
        """The current OAuth 2.0 credentials, renewed through the refresh token when stale."""
        if not self._stale(account['credentials']):
            return account['credentials']
        async with self._refresh_lock:
            current = (await asyncio.to_thread(social_vault.get, account['id']))['credentials']
            if self._stale(current):
                fresh = await self.token_request(account['instance'], current['client_id'], current.get('client_secret') or '',
                                                 {'grant_type': 'refresh_token', 'refresh_token': current['refresh_token']})
                current = {**current, **fresh}
                await asyncio.to_thread(social_vault.update_credentials, account['id'], current)
            account['credentials'] = current
            return current

    async def token_request(self, instance, client_id, client_secret, form) -> dict[str, Any]:
        """``POST /2/oauth2/token`` → stored credential fields (public or confidential client)."""
        headers = {}
        data = {**form, 'client_id': client_id}
        if client_secret:
            headers['Authorization'] = 'Basic ' + base64.b64encode(f'{client_id}:{client_secret}'.encode()).decode()
        async with client() as http:
            body = await _json(await http.post(f'{instance}/2/oauth2/token', data=data, headers=headers), self.label)
        if not body.get('access_token'):
            raise ValueError('X did not return an access token.')
        return {'access_token': body['access_token'], 'refresh_token': body.get('refresh_token') or form.get('refresh_token') or '',
                'expires_at': time.time() + float(body.get('expires_in') or 7200), 'client_id': client_id, 'client_secret': client_secret}

    def authorize_url(self, client_id, redirect_uri, state, verifier) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        return self.AUTHORIZE + '?' + urlencode({
            'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri, 'scope': self.SCOPES,
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})

    async def exchange_code(self, instance, client_id, client_secret, code, redirect_uri, verifier):
        return await self.token_request(instance, client_id, client_secret,
                                        {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri, 'code_verifier': verifier})

    def _tweets(self, account, data) -> list[dict[str, Any]]:
        users = {u['id']: u for u in ((data.get('includes') or {}).get('users') or [])}
        out = []
        for item in data.get('data') or []:
            user = users.get(item.get('author_id')) or {}
            handle = user.get('username') or ''
            reply_to = next((r.get('id') for r in item.get('referenced_tweets') or [] if r.get('type') == 'replied_to'), None)
            out.append(_post(item.get('id'), user.get('name') or handle, handle, item.get('text'), item.get('created_at'),
                             f"https://x.com/{handle or 'i'}/status/{item.get('id')}", reply_to))
        return out

    async def verify(self, instance, auth, credentials):
        url = f'{instance}/2/users/me'
        params = {'user.fields': 'username,name'}
        async with client() as http:
            data = await _json(await http.get(url, params=params, headers=self._sign(auth, credentials, 'GET', url, params)), self.label)
        user = data.get('data') or {}
        return {'handle': user.get('username'), 'display_name': user.get('name') or '', 'user_id': str(user.get('id') or '')}

    async def _feed(self, account, path, limit):
        url = f"{account['instance']}/2/users/{account['user_id']}/{path}"
        params = {'max_results': _limit(limit, 5, 100), **self.FIELDS}
        async with client() as http:
            data = await _json(await http.get(url, params=params, headers=await self._headers(account, 'GET', url, params)), self.label)
        return self._tweets(account, data)

    async def timeline(self, account, limit):
        return await self._feed(account, 'timelines/reverse_chronological', limit)

    async def mentions(self, account, limit):
        return await self._feed(account, 'mentions', limit)

    async def post(self, account, text, reply_to=None):
        url = f"{account['instance']}/2/tweets"
        body: dict[str, Any] = {'text': _text(text)}
        if reply_to:
            body['reply'] = {'in_reply_to_tweet_id': str(reply_to)}
        async with client() as http:
            data = await _json(await http.post(url, json=body, headers=await self._headers(account, 'POST', url)), self.label)
        tweet = data.get('data') or {}
        return _post(tweet.get('id'), account['display_name'] or account['handle'], account['handle'], tweet.get('text') or body['text'],
                     datetime.now(timezone.utc).isoformat(), f"https://x.com/{account['handle']}/status/{tweet.get('id')}", reply_to)

    async def delete_post(self, account, post_id):
        url = f"{account['instance']}/2/tweets/{quote(str(post_id), safe='')}"
        async with client() as http:
            data = await _json(await http.delete(url, headers=await self._headers(account, 'DELETE', url)), self.label)
        if not (data.get('data') or {}).get('deleted', True):
            raise ValueError('X did not delete the post.')


# LinkedIn REST Posts API (202604) and YouTube Data API v3. See
# docs/connected-social-providers.md for scopes, official references and limits.
class LinkedIn:
    id = 'linkedin'
    label = 'LinkedIn'
    auths = ('token',)
    required = {'token': ('access_token',)}

    @staticmethod
    def _headers(credentials):
        return {'Authorization': f"Bearer {credentials['access_token']}",
                'X-Restli-Protocol-Version': '2.0.0', 'Linkedin-Version': '202604'}

    async def verify(self, instance, auth, credentials):
        async with client() as http:
            data = await _json(await http.get(f'{instance}/v2/userinfo', headers=self._headers(credentials)), self.label)
        if not data.get('sub'):
            raise ValueError('LinkedIn did not return the authenticated member id.')
        # OIDC sub is an opaque member id, not a vanity profile slug.
        return {'handle': data['sub'], 'display_name': data.get('name') or '', 'user_id': data['sub']}

    async def post(self, account, text, reply_to=None):
        require_action(self.id, 'reply' if reply_to else 'post')
        text = _text(text)
        if len(text) > 3000:
            raise ValueError('LinkedIn posts are limited to 3000 characters.')
        body = {'author': f"urn:li:person:{account['user_id']}", 'commentary': text,
                'visibility': 'PUBLIC', 'distribution': {'feedDistribution': 'MAIN_FEED',
                'targetEntities': [], 'thirdPartyDistributionChannels': []},
                'lifecycleState': 'PUBLISHED', 'isReshareDisabledByAuthor': False}
        async with client() as http:
            response = await http.post(f"{account['instance']}/rest/posts", json=body, headers=self._headers(account['credentials']))
            await _json(response, self.label)
        post_id = response.headers.get('x-restli-id')
        if not post_id:
            raise ValueError('LinkedIn accepted the request but returned no post id. Check LinkedIn before retrying to avoid duplicates.')
        return _post(post_id, account['display_name'], account['handle'], text,
                     datetime.now(timezone.utc).isoformat(), f'https://www.linkedin.com/feed/update/{quote(post_id, safe=":")}/')

    async def delete_post(self, account, post_id):
        if not re.fullmatch(r'urn:li:(?:share|ugcPost):[0-9]+', str(post_id)):
            raise ValueError('Supply the LinkedIn post URN returned by posting.')
        async with client() as http:
            response = await http.delete(f"{account['instance']}/rest/posts/{quote(post_id, safe='')}",
                                         headers={**self._headers(account['credentials']), 'X-RestLi-Method': 'DELETE'})
            await _json(response, self.label)


class YouTube:
    id = 'youtube'
    label = 'YouTube'
    auths = ('token',)
    required = {'token': ('access_token',)}

    @staticmethod
    def _headers(credentials):
        return {'Authorization': f"Bearer {credentials['access_token']}"}

    @staticmethod
    def _comment(item):
        snippet = item.get('snippet') or {}
        video_id = snippet.get('videoId')
        url = f"https://www.youtube.com/watch?v={quote(video_id, safe='')}&lc={quote(item.get('id') or '', safe='')}" if video_id else ''
        return _post(item.get('id'), snippet.get('authorDisplayName'),
                     (snippet.get('authorChannelId') or {}).get('value'),
                     snippet.get('textOriginal') or _strip_html(snippet.get('textDisplay') or ''),
                     snippet.get('publishedAt'), url, snippet.get('parentId'))

    async def verify(self, instance, auth, credentials):
        async with client() as http:
            data = await _json(await http.get(f'{instance}/youtube/v3/channels', params={'part': 'snippet', 'mine': 'true'},
                                              headers=self._headers(credentials)), self.label)
        items = data.get('items') or []
        if len(items) != 1 or not items[0].get('id'):
            raise ValueError('Authorize one YouTube channel with this token; no unambiguous channel was returned.')
        item = items[0]
        return {'handle': item['id'], 'display_name': (item.get('snippet') or {}).get('title') or '', 'user_id': item['id']}

    async def timeline(self, account, limit):
        async with client() as http:
            data = await _json(await http.get(f"{account['instance']}/youtube/v3/commentThreads",
                params={'part': 'snippet', 'allThreadsRelatedToChannelId': account['user_id'],
                        'maxResults': _limit(limit), 'order': 'time', 'textFormat': 'plainText'},
                headers=self._headers(account['credentials'])), self.label)
        return [self._comment(item['snippet']['topLevelComment']) for item in data.get('items') or []
                if (item.get('snippet') or {}).get('topLevelComment')]

    async def post(self, account, text, reply_to=None):
        require_action(self.id, 'reply' if reply_to else 'post')
        async with client() as http:
            data = await _json(await http.post(f"{account['instance']}/youtube/v3/comments", params={'part': 'snippet'},
                json={'snippet': {'parentId': str(reply_to), 'textOriginal': _text(text)}},
                headers=self._headers(account['credentials'])), self.label)
        if not data.get('id'):
            raise ValueError('YouTube accepted the reply but returned no comment id. Check YouTube before retrying.')
        return self._comment(data)

    async def delete_post(self, account, post_id):
        async with client() as http:
            await _json(await http.delete(f"{account['instance']}/youtube/v3/comments", params={'id': str(post_id)},
                                         headers=self._headers(account['credentials'])), self.label)


ALL_ACTIONS = ['read_timeline', 'read_mentions', 'post', 'reply', 'delete_post']
CAPABILITIES = {
    'x': {'actions': ALL_ACTIONS, 'limitations': 'Text posts and reads; availability depends on X API access, scopes and usage limits.'},
    'bluesky': {'actions': ALL_ACTIONS, 'limitations': 'Text posts, home timeline and mentions. No media uploads.'},
    'mastodon': {'actions': ALL_ACTIONS, 'limitations': 'Text posts, home timeline and mentions; server rules and token scopes apply.'},
    'linkedin': {'actions': ['post', 'delete_post'], 'limitations': 'Personal member text posts and deletion only. Requires openid/profile and w_member_social. No feed, mentions, replies, organization pages or media. Paste a user OAuth access token; no automatic refresh.'},
    'youtube': {'actions': ['read_timeline', 'reply', 'delete_post'], 'limitations': 'read_timeline lists recent top-level comments associated with your channel; reply answers a comment, delete_post deletes a comment you may delete. No mentions, standalone posts, video uploads or community posts. Requires youtube.force-ssl for writes. Paste a user OAuth access token; no automatic refresh.'},
}


def capabilities(provider_id):
    meta = CAPABILITIES[provider_id]
    return {'actions': list(meta['actions']), 'limitations': meta['limitations']}


def require_action(provider_id, action):
    if action not in CAPABILITIES[provider_id]['actions']:
        raise ValueError(f"{social_vault.PROVIDERS[provider_id]['label']} does not support {action} in GrokPot. {CAPABILITIES[provider_id]['limitations']}")


PROVIDERS: dict[str, Any] = {p.id: p for p in (X(), Bluesky(), Mastodon(), LinkedIn(), YouTube())}


def get(provider_id: str):
    provider = PROVIDERS.get(str(provider_id or ''))
    if provider is None:
        raise ValueError('Choose a supported social provider.')
    return provider


def check_credentials(provider_id: str, auth: str, credentials: dict[str, str]) -> dict[str, str]:
    """The credential fields this provider/auth pair needs, all present and non-empty."""
    provider = get(provider_id)
    if auth not in provider.auths:
        raise ValueError(f'{provider.label} accounts connect with: {", ".join(provider.auths)}.')
    cleaned = {k: str(v or '').strip() for k, v in (credentials or {}).items() if isinstance(k, str)}
    missing = [k for k in provider.required[auth] if not cleaned.get(k)]
    if missing:
        raise ValueError(f"Missing {', '.join(missing)}.")
    if any(len(v) > 4096 for v in cleaned.values()):
        raise ValueError('A credential value is too long.')
    return cleaned
