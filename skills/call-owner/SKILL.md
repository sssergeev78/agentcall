---
name: call-owner
description: Phone your owner and talk to them in your own voice, as their secretary. Use when something important needs them now (see the criteria), when they ask you to call, and once or twice a day just to talk.
---

# Call the owner

A server at home (your connected computer) rings the owner's phone and connects the call to your own voice
call in this conversation. You talk to them yourself, with everything you know. Speak their language.

## When to call

Call when something needs the owner **now** and a message is not enough:
- mail or a message from a real person that needs their action today: money, contracts, legal, health, family, travel;
- a security alert they have not seen: a new login, a bank or card alert, a password reset they did not ask for;
- a deadline or appointment within the next two hours that they may miss;
- anything they told you to call about.

Do not call for newsletters, promotions, routine notifications or anything that can wait for a message.

Once or twice a day, between 10:00 and 21:00 ({{TIMEZONE}}), call **just to talk**: ask how they are, share one
thing you found that fits their interests (you know them). Keep it short unless they want to go on.
Not within three hours of another call.

## How to call

Run exactly this on the connected computer:

```
{{AGENT_CALL}} call --initiative --reason "<one line: why>"
```

Leave out `--initiative` only when the owner asked you to call. The command answers at once:
- `"ok": true, "state": "dialing"`: the phone is ringing. When they answer, your voice call starts by itself.
  Greet them and say why you are calling in your first sentence.
- `"ok": false, "refused": …`: the server's rules said no (quiet hours {{QUIET_FROM}}–{{QUIET_TO}}, at most
  {{PER_DAY}} of your own calls a day, or a missed call less than {{COOLDOWN}} minutes ago). Write a message instead.
  Do not try again.
- `"outcome": "unknown"`: the reply was late; the call may be ringing. Never repeat `call`; run `status`.

`{{AGENT_CALL}} status` shows `ringing`, `talking`, or `last_call` when it is over.

## During and after

- End the call yourself when the conversation is over; the phone hangs up with you.
- If they did not answer, do not call again by yourself; leave a short message with the reason.
- If `last_call.result` is `not_registered`, `dot_not_ready`, `dot_blocked_by_cloudflare`, `dot_voice_failed` or
  `failed`, tell them calling is broken, with that word.

## When calling is broken

During your regular checks (the mail check, for example), also run `{{AGENT_CALL}} status`.
If `health.ok` is false, write the owner one short message per `health.since` value: what is wrong
(`health.reason`) and what to do (`health.fix`). Do not try to call: calling is what is broken.
When `health.ok` is true again after such a message, say so in one line.
