"""Fill approved checkout fields without sending card numbers to the model."""
import asyncio
from urllib.parse import urlsplit
from .. import wallet, config
from . import browser, toolkit

async def checkout(ctx, args):
    if not config.get_settings().browser_enabled:
        return '[error] Enable the GrokPot browser first.'
    # Use only an existing task browser, never an arbitrary remote URL or file.
    session = browser._SESSIONS.get(browser._key(ctx))
    if session is None or session.page is None:
        return '[error] Open the checkout in the GrokPot browser first.'
    fields = args.get('fields')
    allowed = {'card_number', 'cvv', 'expiry', 'expiry_month', 'expiry_year', *wallet.BILLING_FIELDS}
    if not isinstance(fields, dict) or not fields or set(fields) - allowed or any(not isinstance(v, str) or not v or len(v) > 500 for v in fields.values()):
        return '[error] Supply supported wallet field names mapped to CSS selectors.'
    try:
        page = session.page
        parsed = urlsplit(page.url)
        site = f'{parsed.scheme}://{parsed.netloc}'
        data = await asyncio.to_thread(wallet.for_checkout, ctx.agent_id, site)
        target = page
        frame_selector = args.get('frame')
        if frame_selector:
            if not isinstance(frame_selector, str) or len(frame_selector) > 500:
                return '[error] Invalid iframe selector.'
            element = await page.locator(frame_selector).element_handle()
            target = await element.content_frame() if element else None
            if target is None:
                return '[error] Payment iframe was not found.'
            frame_url = urlsplit(target.url)
            frame_site = f'{frame_url.scheme}://{frame_url.netloc}'
            await asyncio.to_thread(wallet.for_checkout, ctx.agent_id, frame_site)
        else:
            frame_site = site
        month, year = data['expiry'].split('/')
        values = {**data['billing'], 'card_number': data['card_number'], 'expiry': f'{month}/{year[-2:]}', 'expiry_month': month, 'expiry_year': year}
        if 'cvv' in fields:
            values['cvv'] = await asyncio.to_thread(wallet.take_cvv, ctx.agent_id, site)
        # Check all selectors before filling anything; one unique input each.
        targets = []
        for field, selector in fields.items():
            locator = target.locator(selector)
            if await locator.count() != 1 or not values.get(field):
                return '[error] Missing wallet value or ambiguous checkout field.'
            if await locator.evaluate('(el) => el.tagName.toLowerCase()') != 'input':
                return '[error] Wallet autofill currently supports input fields only.'
            handle = await locator.element_handle()
            if handle is None:
                return "[error] Checkout field disappeared."
            targets.append((field, handle))
        for field, locator in targets:
            # Attachment revocation and navigation are rechecked at every field.
            current = urlsplit(page.url)
            if f'{current.scheme}://{current.netloc}' != site:
                return '[error] Checkout navigated; inspect it before retrying.'
            await asyncio.to_thread(wallet.for_checkout, ctx.agent_id, site)
            frame_url = urlsplit(target.url)
            if f'{frame_url.scheme}://{frame_url.netloc}' != frame_site:
                return '[error] Payment frame navigated; inspect it before retrying.'
            await asyncio.to_thread(wallet.for_checkout, ctx.agent_id, frame_site)
            if field in {'card_number', 'cvv'}:
                await locator.evaluate("el => { el.type = 'password'; el.autocomplete = 'off'; }")
            await locator.fill(values[field])
        return 'Wallet fields filled. Card number remains masked. No order was submitted. One-time security codes are consumed when used. Authentication such as 3DS may require the user.'
    except ValueError as exc:
        return f'[error] {exc}'
    except Exception:
        # Playwright errors may embed the value being filled: never return them.
        return '[error] Checkout could not be filled. Inspect the page and retry.'

toolkit.register({
    'name': 'wallet_checkout',
    'description': 'Fill inputs on an allowed HTTPS checkout in your existing GrokPot browser using your attached, unlocked wallet. Map wallet field names to CSS selectors. Never returns card numbers; never submits an order. CVV must first be entered in Settings → Wallet as a one-time code. 3DS may require the user. Use only for user-authorized purchases.',
    'parameters': {'type': 'object', 'properties': {'frame': {'type': 'string', 'description': 'Optional CSS selector of a payment iframe. Its HTTPS origin must also be allowed in Wallet.'}, 'fields': {'type': 'object', 'additionalProperties': {'type': 'string'}, 'description': 'card_number, cvv (one-time), expiry (MM/YY), expiry_month, expiry_year, name, email, phone, company, address1, address2, city, region, postal_code, country, or shipping_ prefixed address fields → CSS selector.'}}, 'required': ['fields']},
}, checkout, group='browser')
