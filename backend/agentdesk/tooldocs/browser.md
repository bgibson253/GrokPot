---
name: browser
title: Browser
icon: 🧭
group: browser
kind: builtin
---

# Browser

Drives a real headless Chromium, one action per call. Start with `action: "open"` and a URL: it returns the title, the URL, the readable text, the links and the form fields, so you pick your next selector out of that. Then `click`, `type`, `press`, `scroll`, `back`, `screenshot` and `close`. The browser stays open across calls for the whole task, so open once and keep acting on the same page.

## When to use it

- The page needs JavaScript, a login, a click or a form — anything `web_fetch` comes back empty on.
- You must interact: search a site's own box, page through results, accept a dialog.
- For a plain article, use `web_fetch`. It is much faster and cheaper.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `action` | string | yes | What to do. One of `open`, `click`, `type`, `press`, `scroll`, `screenshot`, `back`, `close`. |
| `url` | string | no | For 'open': the page to load. |
| `selector` | string | no | For 'click' and 'type': a CSS selector (#id, .class, [name='q']) or the visible text of the element. |
| `text` | string | no | For 'type': the text to enter. |
| `enter` | boolean | no | For 'type': press Enter afterwards (submits most forms). |
| `key` | string | no | For 'press': a key name, e.g. 'Enter'. |
| `direction` | string | no | For 'scroll': 'down' (default) or 'up'. |

## Example

```json
{
  "tool": "browser",
  "arguments": {
    "action": "type",
    "selector": "[name='q']",
    "text": "logical replication",
    "enter": true
  }
}
```

## Cautions

- Requires Playwright and its Chromium (`POST /api/browser/install`), and must be enabled in Settings.
- Selectors go stale the moment the page changes. Re-read what `open` or the last action returned instead of reusing an old one.
- `close` when you are done, so the browser is not left holding memory for the rest of the task.
- Never type credentials, and do not use it to click through anything that spends money or sends a message on the user's behalf.
- `screenshot` saves a PNG into the workspace — read it with `view_image`.

*Available to: worker, lead, administrator.*
