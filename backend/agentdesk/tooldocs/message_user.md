---
name: message_user
title: Message the user
icon: 📣
group: messaging
kind: builtin
---

# Message the user

Sends a message straight to the user without waiting to be asked, either into the in-app chat or out to a channel (`telegram`, `discord`, `slack`, `whatsapp`, `email`, `imessage`, `twilio_sms`). Omit `channel` to use whichever the user prefers.

## When to use it

- Something they need to know now: a finding that changes the plan, a blocker, a question that stops the work.
- When a long task reaches a milestone the user is waiting on.
- Not for progress narration — the transcript already shows what you are doing.

## Parameters

| Parameter | Type | Required | What it is |
| --- | --- | --- | --- |
| `text` | string | yes | What to tell the user. |
| `channel` | string | no | Where to send it: 'chat' for the in-app chat, or a channel id (telegram, discord, slack, whatsapp, email, imessage, twilio_sms). Omit to use the user's preferred channel. |

## Example

```json
{
  "tool": "message_user",
  "arguments": {
    "text": "Three of the five pricing pages now need a login. Should I stop tracking those?",
    "channel": "chat"
  }
}
```

## Cautions

- Sending to an external channel is treated as risky: in `risky` approval mode it waits for the user's confirmation.
- This reaches a person, possibly on their phone at night. One message, the point first, no filler.
- Never put a secret, a credential or a long dump in it.

*Available to: worker, lead, administrator, concierge.*
