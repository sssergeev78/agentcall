# Can a program reach a dot's own voice without the call UI?

Notes from 2026-12-05/06, from public documentation and from using the product as its owner would.

## Documented today

| Surface | What it gives | Dot? |
|---|---|---|
| iOS App Intent "Open your dot", mode Call | starts a call with a chosen dot; runs from Shortcuts and automations; "requires authentication" | yes, on iPhone only |
| `codex app-server` `thread/realtime/*` (experimental) | programmatic voice for a thread: start/stop, appendAudio, outputAudio; transports websocket, webrtc, existingCall | no: local threads only, nothing about dots in its schema |
| Realtime API over SIP | programmatic voice over SIP | no: a separate model session, not your dot |
| Workspace Agents API (Business/Enterprise) | text runs of workspace agents | not documented for dots |
| Help Center | "Your dot cannot initiate calls to you at launch"; the dot's phone number is for text | — |

learn.chatgpt.com/docs/dots/channels (read 2026-12-05 and again 2026-12-06, nearly unchanged):
- "Calls initiated by your dot are planned for after launch." Calls happen only in the ChatGPT apps and the desktop
  browser.
- "You can type messages while you're talking"; ending a call ends the voice conversation, while assigned work can
  continue: the call is part of the dot's own conversation.
- Texting (iMessage, RCS) is a Pro beta in the U.S., Canada and Mexico, one-to-one and without calls: "Your dot can
  only text you, and you're the only one who can text your dot."
- In Slack a dot responds to its owner by default, can be instructed to engage with others, and can ask its owner
  privately what they are comfortable sharing. Nothing documents one dot contacting another.

## What this means

- There is no documented programmatic voice interface for a dot. The documented realtime interface exists for
  threads in `codex app-server`, but not for dots.
- In the web client a dot's call lives in the page itself, with the browser's microphone and speaker, so an ordinary
  phone call cannot reach a dot without a browser in between. This project presses the page's own call button, as
  its owner would, and bridges the audio.
- The interface that would make this clean — thread-scoped realtime voice for the user's own dot — is what to ask
  OpenAI for, or to wait for; it is requested in openai/codex issue #66063 (2026-12-06). The voice driver here is pluggable (`dot_driver`), so
  an official interface would replace one module.

## Used today

The dedicated Chrome on an invisible display presses the call control by its accessible label; audio goes through
PipeWire cables and Asterisk AudioSocket to SIP. Both directions verified on 2026-12-05/06.
