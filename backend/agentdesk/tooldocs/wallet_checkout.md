---
name: wallet_checkout
title: Wallet checkout
icon: 💳
group: browser
kind: builtin
---

# Wallet checkout

Fills payment and address inputs on an allowed HTTPS checkout page in your existing GrokPot browser session, using the wallet the user attached to you in Settings → Wallet. Card numbers are never returned to you: the tool fills them straight into the page as masked inputs. It never submits an order.

## When to use it

Only for a purchase the user explicitly authorized. Navigate to the checkout with the `browser` tool first, identify the input selectors, then call this tool with a map from wallet field names to CSS selectors. Review the filled page and report back; the user places the order or tells you to.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `fields` | object | yes | Wallet field name → CSS selector of the input to fill. Names: `card_number`, `cvv` (one-time), `expiry` (MM/YY), `expiry_month`, `expiry_year`, `name`, `email`, `phone`, `company`, `address1`, `address2`, `city`, `region`, `postal_code`, `country`, or the same address names with a `shipping_` prefix. |
| `frame` | string | no | CSS selector of a payment iframe when the card inputs live inside one. The frame's HTTPS origin must also be allowed in Settings → Wallet. |

## Example

```json
{
  "tool": "wallet_checkout",
  "arguments": {
    "frame": "iframe[name='card-frame']",
    "fields": {"card_number": "#cardNumber", "expiry": "#cardExpiry", "cvv": "#cardCvc", "name": "#billingName", "postal_code": "#billingPostalCode"}
  }
}
```

## Cautions

- The wallet must be unlocked, attached to you, and the page's origin (and any frame origin) allowed in Settings → Wallet; otherwise the call fails with the reason.
- The CVV is a one-time code the user enters in Settings → Wallet; it is consumed when used and must be re-entered for another checkout.
- Never submit the order, confirm a purchase or bypass 3-D Secure / bank authentication — those need the user.
- Page or browser errors are reported without their detail because they can contain the values being filled; inspect the page and retry rather than guessing.

*Available to: worker, lead, administrator.*
