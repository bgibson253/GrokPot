"""Agent access to saved email accounts without returning login passwords."""
import asyncio
import json
from urllib.parse import urlsplit

from .. import config, email_vault
from . import browser, toolkit


CREATION_PROMPT = '''You are the email account creation agent in GrokPot's Emails tab.
Create only the one Proton or Gmail account requested by the user, using the selected model and available tools. The current step order, provider notes and blocker rules are built into this workflow; no separately attached signup skill is required.
Use browser for the provider website and email_account for saved credentials. The password is generated and encrypted by GrokPot; never generate, read, print, copy or store passwords in prompts, chat, memory, files or other tools. The browser runs headless in the background; rely on the browser tool's returned page text, "Form fields" list and screenshots.
Tool budget: each run has a limited number of tool calls. Never type one character per call. Use browser type (or email_account fill) with a selector for the whole field, then one click/Enter to submit. Fields listed with frame=… live inside an iframe; the tools search frames and prefer the visible match, so use the same selector and ignore entries marked hidden. Take a screenshot only when the text report is unclear.
Credentials: fill username, email, password and confirm_password only with email_account fill. Try the saved preferred username first. If the provider reports it is taken or unavailable, call email_account rename without a username: GrokPot appends a numeric suffix and saves the new result. Fill the username field again with the new saved address and resubmit; repeat, up to eight attempts, before reporting blocked. Pass an explicit username to rename only when the provider's displayed rules require a specific change (for example a length limit). For Gmail, changing dots alone does not produce a different address. The saved address after rename is the address to verify.
Personal details: never invent a real identity, date of birth, phone number or recovery contact. Use only details explicitly present in the task, choose ordinary non-identity preferences yourself, and skip optional recovery or personal fields. If the provider requires an unavailable identity or contact detail, call email_account blocked with the exact reason and stop. Do not buy a plan.
Blockers: when the provider demands a CAPTCHA, phone/SMS or email code, QR/device confirmation, two-factor setup, unavailable identity detail or any other step that available authorized tools cannot finish, call email_account blocked with the exact reason. Do the same for rate limits, "try again later", unsupported regions and username rules that remain unsatisfied after the bounded retries. Never bypass verification or use someone else's identity or contact details. Stop retrying and report the blocker truthfully without asking the user to participate in the headless browser.
Completion: after onboarding open the inbox (https://mail.proton.me or https://mail.google.com), find the exact signed-in address on the page (account menu or header), then call email_account complete with verified_username. GrokPot itself checks that the open inbox shows that address; a draft, a submitted form or a welcome screen is not proof of account creation. If the check fails, do not claim the account exists. Report failures truthfully; drafts are kept for retry. Other agents can use shared completed accounts, or accounts assigned specifically to them, with email_account list/fill while the vault is unlocked.
Retry: on Continue inspect the existing browser first (browser scroll). If it belongs to a different saved account, close it and open a fresh provider page. If the browser was lost, try signing in with the saved credentials before attempting signup again. Preserve incomplete signup progress for retry.

Built-in provider guidance:
- Inspect the page after each navigation or submission; choose selectors from the current "Form fields". Read validation errors before retrying. If a submission may have succeeded, try the saved login before restarting signup.
- Gmail: open https://accounts.google.com/signup (name → birthday and gender → choose a Gmail address → password → phone/recovery/review steps). Use letters, digits and dots for usernames within the displayed limit. After onboarding open https://mail.google.com and check the signed-in address.
- Proton: open https://account.proton.me/mail/signup?plan=free (Free plan preselected). The username input is inside an iframe; keep the domain @proton.me. Fill username and password securely, click Create account, complete the human-verification step if a CAPTCHA can be solved with available tools, skip display-name and recovery setup, then open https://mail.proton.me and check the signed-in address.
- Stop retrying on rate limits or mandatory unavailable verification, retain credentials and mark blocked. Signup guidance cannot guarantee provider acceptance.
References: https://support.google.com/mail/answer/56256 and https://proton.me/support/create-a-free-email-account-address . Page wording may change; use the current visible form.'''

CHECKPOINTS = ('blocked', 'needs_user')
DEFAULT_REASONS = {'blocked': 'Provider refused autonomous signup.',
                   'needs_user': 'Provider requires a verification step the agent cannot complete.'}


def origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError('Email credentials require the provider HTTPS site.')
    return f'https://{parsed.hostname}'


async def _visible_inputs(page, selector):
    """``(frame, locator)`` for every visible ``<input>`` matching ``selector`` in any frame.

    Proton keeps a hidden twin of its iframe-hosted username input in the main
    document; only visible inputs count, so the twin never shadows the real field.
    """
    found = []
    for frame in browser._frames(page):
        try:
            locator = frame.locator(selector)
            total = await locator.count()
        except Exception:  # noqa: BLE001 - not a usable selector in this frame
            continue
        for index in range(min(int(total or 0), 10)):
            candidate = locator.nth(index)
            try:
                if not await candidate.is_visible():
                    continue
                if await candidate.evaluate('(el) => el.tagName.toLowerCase()') != 'input':
                    continue
            except Exception:  # noqa: BLE001 - detached while checking
                continue
            found.append((frame, candidate))
    return found


async def _page_shows(page, address):
    """Whether the open page (any frame, markup or text) contains ``address``."""
    needle = address.lower()
    for frame in browser._frames(page):
        for read in (frame.content, lambda: frame.evaluate(browser._TEXT_JS)):
            try:
                text = await read()
            except Exception:  # noqa: BLE001 - detached frame, missing method on a stub
                continue
            if needle in str(text or '').lower():
                return True
    return False


async def email_account(ctx, args):
    try:
        action = args.get('action')
        creator = ctx.agent_id == config.get_settings().email_agent_id
        if action == 'list':
            state = await asyncio.to_thread(email_vault.status)
            if state['locked']:
                raise ValueError('Email vault is locked. Unlock it in the Emails tab.')
            return json.dumps([
                r for r in state['accounts']
                if creator or (
                    r['status'] == 'ready'
                    and (r['shared'] or ctx.agent_id in r.get('agent_ids', []))
                )
            ])
        record = await asyncio.to_thread(email_vault.get, args.get('account_id'), ctx.agent_id)
        if action in ('rename', 'blocked', 'needs_user', 'complete') and not creator:
            raise ValueError('Only the email creation agent can update a signup.')
        if action == 'rename':
            if record['status'] == 'ready':
                raise ValueError('This account is already complete.')
            requested = (args.get('username') or '').strip()
            for _ in range(20):
                # No username: preserve the current base and append a numeric suffix.
                candidate = requested or email_vault.extend(record['provider'], record['username'], 4, True)
                try:
                    result = await asyncio.to_thread(email_vault.update, record['id'], username=candidate)
                except ValueError as exc:
                    if requested or 'already saved' not in str(exc):
                        raise
                    continue
                return json.dumps({**result, 'next': 'Fill the username field again with this saved address before submitting.'})
            raise ValueError('Could not choose a distinct username. Try again.')
        if action in CHECKPOINTS:
            if record['status'] == 'ready':
                raise ValueError('This account is already complete.')
            reason = ' '.join(str(args.get('reason') or '').split())[:300] or DEFAULT_REASONS[action]
            # needs_user remains an input-compatible alias for older agents, but autonomous
            # signup never asks the user to take over a provider flow.
            await asyncio.to_thread(email_vault.update, record['id'], status='blocked', blocker=reason)
            return (f'Signup blocked: {reason} The account is NOT created. Report the exact refusal without '
                    'requesting user input; saved credentials and browser progress are retained for retry.')
        if action not in ('fill', 'complete'):
            raise ValueError('Use list, fill, rename, blocked, needs_user or complete.')
        if not config.get_settings().browser_enabled:
            raise ValueError('Enable the GrokPot browser in Settings first.')
        session = browser._SESSIONS.get(browser._key(ctx))
        if session is None or session.page is None:
            raise ValueError('Open the provider page with the browser tool first.')
        page = session.page
        site = origin(page.url)
        provider = email_vault.PROVIDERS.get(record['provider'])
        allowed_origins = ({record.get('login_url')} if provider is None else set(provider['origins']))
        allowed_origins.discard(None)
        if action == 'complete':
            if provider is None:
                raise ValueError('An imported account is already ready to use.')
            if site != provider['mail_origin']:
                raise ValueError('Open the new account inbox and verify its address before marking it complete.')
            # Confirmation is explicit: task completion alone never creates an account.
            if args.get('verified_username', '').strip().lower() != record['username']:
                raise ValueError('Supply the exact verified_username shown for the signed-in account.')
            # And it is checked: the open inbox itself must show the exact address.
            if not await _page_shows(page, record['username']):
                raise ValueError(f"The open page does not show {record['username']}. Open the inbox, "
                                 'confirm the signed-in address (account menu or header), then retry.')
            result = await asyncio.to_thread(email_vault.update, record['id'], status='ready')
            return json.dumps(result)
        if site not in allowed_origins:
            raise ValueError('Email credentials can only be filled on this provider login/signup site.')
        fields = args.get('fields')
        if not isinstance(fields, dict) or not fields or set(fields) - {'username', 'email', 'password', 'confirm_password'}:
            raise ValueError('Map username, email, password or confirm_password to unique input selectors.')
        allowed = allowed_origins | (set(provider.get('frame_origins') or ()) if provider else set())
        targets = []
        for name, selector in fields.items():
            if not isinstance(selector, str) or not selector or len(selector) > 500:
                raise ValueError('Invalid input selector.')
            matches = await _visible_inputs(page, selector)
            if len(matches) != 1:
                raise ValueError('Each selector must match exactly one visible input (frames are searched too). '
                                 'Inspect the page and choose a more specific selector.')
            frame, locator = matches[0]
            try:
                frame_site = origin(str(getattr(frame, 'url', '') or page.url))
            except ValueError:
                raise ValueError('That input is not on the provider signup site.') from None
            if frame_site not in allowed:
                raise ValueError('That input is not on the provider signup site.')
            handle = await locator.element_handle()
            if handle is None:
                raise ValueError('An input disappeared. Inspect the page again.')
            if name in {'password', 'confirm_password'} and await handle.evaluate('(el) => el.type') != 'password':
                raise ValueError('Passwords can only be filled into masked password inputs.')
            targets.append((name, handle))
        for name, handle in targets:
            if origin(page.url) != site:
                raise ValueError('The page navigated. Inspect it before retrying.')
            # Recheck lock/sharing revocation at every field.
            record = await asyncio.to_thread(email_vault.get, record['id'], ctx.agent_id)
            value = record['password'] if name in {'password', 'confirm_password'} else record['username']
            if name == 'username':
                value = value.split('@')[0]
            try:
                await handle.fill(value)
            except Exception:
                return '[error] Email input could not be filled. Inspect the page and retry.'
        session.touch()
        return 'Saved login fields filled. Password remains private. No form was submitted.'
    except ValueError as exc:
        return f'[error] {exc}'
    except Exception:
        # Browser exceptions can contain the filled password. Do not log or return them.
        return '[error] Email operation failed. Inspect the provider page and retry.'


toolkit.register({
    'name': 'email_account',
    'description': 'Use saved email logins from the unlocked Emails vault. list shows completed accounts shared with or assigned to this agent (and Proton/Gmail drafts to the email agent), including the allowed login_url for manually added accounts. fill securely fills provider login/signup inputs, including supported provider iframes, without exposing passwords. Only the email agent may rename an unfinished signup, record blocked when autonomous signup cannot continue, or complete after the open inbox shows the exact account address. needs_user is a legacy alias for blocked. Never put passwords in chat or other tools.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['list', 'fill', 'rename', 'blocked', 'needs_user', 'complete']},
        'account_id': {'type': 'string'}, 'username': {'type': 'string'},
        'reason': {'type': 'string', 'description': 'For blocked/needs_user: the exact checkpoint or refusal, e.g. "CAPTCHA" or "phone verification".'},
        'verified_username': {'type': 'string', 'description': 'Exact signed-in email address verified in the inbox; required for complete.'},
        'fields': {'type': 'object', 'additionalProperties': {'type': 'string'}, 'description': 'username (local part), email (full address), password or confirm_password → CSS input selector.'},
    }, 'required': ['action']},
}, email_account, group='browser')
