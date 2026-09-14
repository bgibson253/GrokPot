---
name: web_search
title: Web search
icon: 🔎
group: web
kind: builtin
---

# Web search

Searches the web through DuckDuckGo and returns the top results as a numbered list: title, URL and snippet for each one. It never opens the pages — pick the promising URLs out of the list and read them with `web_fetch`.

## When to use it

- You need a fact you cannot derive yourself: a price, a version, a date, who owns what.
- You do not yet know which page holds the answer. If you already have the URL, go straight to `web_fetch`.
- Ask 2-3 differently-worded queries rather than one — use the words someone who already knows the answer would use.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `query` | string | yes | Search query. |
| `max_results` | integer | no | How many results (default 5, max 10). |

## Example

```json
{
  "tool": "web_search",
  "arguments": {
    "query": "postgres 16 logical replication limitations",
    "max_results": 5
  }
}
```

## Cautions

- Snippets are written by the search engine, not the source. Never quote a number straight out of one — open the page.
- `max_results` is clamped to 1-10; asking for more silently gives you 10.
- Results are ranked, not ordered by date. For anything time-sensitive, check the page itself for a date.

*Available to: worker, lead, administrator.*
