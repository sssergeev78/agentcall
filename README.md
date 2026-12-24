# agentcall — your ChatGPT dot on the phone

Your own ChatGPT dot calls your phone in its own voice, with its own memory, when something needs you;
and you can call your dot from your phone. It is the same dot you talk to in ChatGPT — no second model,
no text-to-speech, no speech recognition, no screen reading. A small server at home bridges the dot's
own voice call to an ordinary SIP phone call.

```
 the dot decides to call ──► agent-call call --reason "…"        (answers at once)
                                     │
                       resident service on your machine
         ┌───────────────────────────┴───────────────────────────┐
   dedicated Chrome, the dot's tab                         Asterisk (unprivileged)
   on an invisible display; the page's own                 this machine's extension ──TLS/SRTP──► SIP provider
   call button pressed over the DevTools pipe                                                  └──► your phone app
         │  dot's voice ─► PipeWire cable ─► AudioSocket ─► phone
         │  your voice  ◄─ PipeWire cable ◄─ AudioSocket ◄─ phone
```

Both directions work and were verified with real calls (November–December 2026): the dot calls you, you
call the dot by dialing this machine's extension, and the dot hangs up by itself when the conversation is over.

## What you need

| | |
|---|---|
| a machine that is always on | Linux with a user session (PipeWire); tested on Ubuntu 24.04 amd64. A desktop session is needed once, for signing in |
| Python | 3.12 or later |
| Google Chrome | the `.deb` from google.com/chrome (installing it needs sudo once). Any Chromium works for the tests |
| a SIP provider | extensions on one PBX: one for this machine, one for each of your devices (the SIP app on your phone, a headset, a desk phone). Tested: Zadarma, whose internal calls are free |
| a phone | the provider's SIP app (or any SIP app) signed in as the second extension, notifications allowed |
| ChatGPT | your account with a dot, and this machine connected to the dot as its computer, so the dot can run the call command here: the ChatGPT desktop app open on this machine, then the dot's profile → Computers (learn.chatgpt.com/docs/dots/computers-and-apps). Without it you can still call the dot; it cannot call you |

Asterisk and Xvfb need no root: `./install.sh` downloads them from your distribution's own archive and unpacks
them into `~/.local/share/agentcall`, with the dependency packages apt itself would add (on a minimal Ubuntu 24.04:
98 + 60 packages, about 410 MB, half a minute). `./install.sh --system` installs them with `sudo apt-get` instead.

A desktop Ubuntu has everything else. A bare server needs, once, besides Chrome:

```
sudo apt-get install pipewire-bin pipewire-pulse wireplumber libpulse0 x11-xkb-utils
```

(`x11-xkb-utils`: Xvfb runs exactly `/usr/bin/xkbcomp`, which cannot be unpacked elsewhere.)

## Install

```
git clone https://github.com/sssergeev78/agentcall ~/agentcall     # any directory works
cd ~/agentcall
./install.sh --language en      # your ChatGPT account's language; with several dots add --dot-url <its address>
```

Nothing to pip-install: it runs from this checkout with the system Python and has no dependencies.

The installer is safe to run again: it never overwrites your config or trunk file (only `asterisk_root` and `xvfb`
are corrected in the config when they moved) and never restarts a running service. It writes:

| file | what |
|---|---|
| `~/.config/agentcall/config.json` | settings (below) |
| `~/.config/agentcall/trunk.json` | your SIP extension, mode 600 — fill it in (next section) |
| `~/.config/systemd/user/agentcall.service` | the resident service for this checkout |
| `~/.codex/skills/call-owner/` | the skill that tells your dot when and how to call (when `~/.codex` exists; else `--skill-dir`) |
| `~/.codex/rules/agentcall.rules` | only with `--codex-rules`: lets the dot run `call`, `status` and `end` without an approval prompt; restart the ChatGPT app once |

Then:

1. Fill in `~/.config/agentcall/trunk.json`, then `systemctl --user enable --now agentcall`.
   On a server without a desktop login also run `loginctl enable-linger $USER` once, so the service and
   PipeWire start at boot.
2. `scripts/agent-call login` opens your dot's Chrome profile as a normal window on this machine's screen.
   Sign in to ChatGPT yourself; the window closes by itself after the sign-in and the dot's tab moves back to
   the invisible display. Nothing types or clicks for you during sign-in. A server without a desktop needs a
   graphical session of this user once for this step (console or remote desktop); there is no headless sign-in.
3. `scripts/agent-call doctor` — every check with its fix; then `scripts/agent-call selftest` (audio through
   Chrome both ways, no phone) and `scripts/agent-call call --reason test`.
4. Tell your dot about its new skill (an example message is near the end of this file).

### Optional: check sign-in automatically after graphical login

The resident service already starts at boot when enabled. On a systemd desktop, opt in to a
separate **manual sign-in check** with:

```sh
./install.sh --autostart-login
```

The user timer is enabled for the next graphical session and waits 150 seconds for the
service and its health checks. It only opens the normal sign-in window for a confirmed
`signed_out` or `browser_check` problem. Healthy, busy, unknown, headless and unrelated
outage states are left alone. The owner still signs in or passes the browser check by hand;
no passwords, automated verification, calls or retries are involved. An already running
service is not restarted; on an upgrade the new command becomes available when the service
is next restarted normally. A graphical session must activate `graphical-session.target`;
headless or unsupported desktops can continue to use `scripts/agent-call login`.

To disable the optional check (the calling service remains enabled):
```sh
systemctl --user disable --now agentcall-login.timer
```

## SIP provider (`trunk.json`)

| key | default | meaning |
|---|---|---|
| `login`, `password` | — | this machine's extension (Zadarma: `<PBX number>-<extension>`, e.g. `123456-103`) |
| `peer_extension` | `100` in the template | your phone's extension on the same PBX. A list, e.g. `["100", "101"]`, for several devices of yours (phone, headset, desk phone): the dot rings them all at once, the first to answer takes the call, and any of them can call the dot. No other number is dialed or answered |
| `server` | `pbx.zadarma.com` | registrar |
| `port` | 5061 for `tls`, 5060 otherwise | |
| `transport` | `tls` | `tls`, `tcp` or `udp` |
| `media_encryption` | `sdes` | `sdes` (SRTP; also written `srtp`, `srtp-mand`) or `no` |
| `networks` | Zadarma's for `pbx.zadarma.com`, else none | addresses your provider sends incoming calls from (CIDR list), besides `server` itself |

Zadarma, as tested: a virtual PBX with extension 100 signed in to the Zadarma app on the phone and extension 103
for this machine; TLS to `pbx.zadarma.com:5061`, SRTP. Calls between the two are internal and free.
Another provider: put its registrar, transport and source networks in the file; if registration fails,
`~/.local/state/agentcall/asterisk/asterisk.out` shows why (`"sip_debug": true` in the config logs SIP messages).

## Commands

```
scripts/agent-call call --reason "letter from the bank"           # you asked for it: no limits
scripts/agent-call call --initiative --reason "important letter"   # the dot's own decision: rules apply
scripts/agent-call status                                          # idle / preparing / dialing / ringing / connecting_dot / talking / signing_in; health; last call
scripts/agent-call end
scripts/agent-call login                                           # one-time sign-in window
scripts/agent-call inspect                                         # dot page state and button labels
scripts/agent-call discover                                        # press the call button once, record the controls
scripts/agent-call selftest                                        # audio through Chrome both ways, no phone
scripts/agent-call doctor                                          # what is missing, with the fix for each item
```

`call` answers within a second: `{"ok": true, "call_id": "…", "state": "dialing"}`, `{"ok": true, "already": true, …}`
while a call is in progress (never a second dial), or `{"ok": false, "refused": "quiet hours 22:00-08:00"}` for an
initiative call outside the rules. How a call ended is in `status` → `last_call.result`: `answered`, `no_answer`,
`busy`, `not_registered`, `dot_not_ready`, `dot_blocked_by_cloudflare`, `dot_voice_failed`, …

A call: this machine dials your phone → on answer a soft chime plays and the dot's own voice call starts in its
tab → the chime stops at the dot's first word and your voice is let through → whoever hangs up first ends both
sides. Calling the dot: dial this machine's extension from your phone app; only `peer_extension` is answered.
One `intent` line is written to `~/.local/state/agentcall/calls.jsonl` before dialing, one `final` line after.

## When calling is broken

`status` carries `health`: `{"ok": false, "reason": "browser_check", "since": "…", "fix": "…"}`, checked once a minute
between calls. Reasons: `signed_out`, `browser_check` (ChatGPT's "Just a moment…" page), `dot_not_ready`,
`dot_call_stuck`, `audio_not_isolated`, `not_registered`, `no_dot_driver`, `signing_in`; `ok` is `null` until the first
check after a start. Going from ok to a problem takes two checks in a row, so a page reload is not an alarm; recovery
and a sign-in in progress count at once. Each change is written to `~/.local/state/agentcall/health.json`, and an
ongoing problem keeps its `since` across a restart of the service.

The skill asks the dot to run `status` during its regular checks and to write you once per problem, so you learn of
it from the dot instead of from a missed call. Tell your dot once, for example:

> During your regular mail checks, also run the `status` command from your `call-owner` skill. If `health.ok` is
> false, write me once what is wrong and what to do; don't call.

## The dot's own calls: rules

Calls the dot starts by itself (`--initiative`) follow the owner's rules; calls you ask for skip them.

- quiet hours 22:00–08:00 in `rules.timezone` (default: this machine's time zone);
- at most 4 of its own calls a day;
- 10 minutes after a missed call;
- never an automatic redial.

## Configuration (`config.json`)

| key | default | |
|---|---|---|
| `dot_driver` | `chrome` (written by the installer; `none` if absent) | `chrome`: the dot's own web page in a dedicated Chrome; `none`: the phone side only |
| `dot_url` | `https://chatgpt.com/dots/home` | opens your dot when the account has one; else your dot's own address |
| `ui_language` | from `$LANG` | your ChatGPT account's language (`en`, `ru`, `de`, `pt_PT`, …); Chrome must match it, or its translator rewrites the page mid-call |
| `labels` | built in: English, Russian | accessible names of the dot's call buttons, see "Other languages" |
| `virtual_display` | `:77` (written by the installer; if absent, the dot's Chrome opens on your own screen) | the invisible X display the dot's Chrome lives on |
| `inbound_port` | `9103` | local port on which Asterisk hands your calls to the service |
| `ring_seconds`, `max_minutes` | `55`, `30` | |
| `rules` | above | `timezone`, `quiet_hours` (or `null`), `initiative_per_day`, `cooldown_minutes_after_missed` |
| `asterisk_root`, `xvfb`, `chrome`, `profile`, `credentials` | set by the installer | paths; `asterisk_root` `"/"` for a system Asterisk |
| `nat_public_media` | `true` | announce the STUN-learned public address for media (needed behind home NAT) |

## Other languages

The call buttons are found by their accessible names. English and Russian are built in. For another language:
after signing in, run `scripts/agent-call inspect`, note the call button's label, put it in the config as
`"labels": {"start": ["<label>"]}`, restart the service (`systemctl --user restart agentcall`), then run
`scripts/agent-call discover`: it presses the button once and lists the controls of a live call, among them the
hang-up label for `"hangup"`.

## Other systems

Ubuntu 24.04 or later is covered by the installer. Debian 12 and 13 ship no Asterisk package (and Debian 12 has
Python 3.11), so Debian is "elsewhere" too. Elsewhere install Asterisk 20 (with `res_pjsip`, `res_srtp`,
`chan_audiosocket`) and Xvfb with your package manager, run `./install.sh`, and set `"asterisk_root": "/"` and
`"xvfb"` in the config; `scripts/agent-call doctor` checks every module and library and starts Xvfb for a moment. Module directories are
found in the Debian, Fedora (`lib64`) and Arch layouts; only Ubuntu 24.04 amd64 is tested. arm64 should work, but
Google Chrome has no arm64 Linux build. Without systemd, run `scripts/agent-call serve` under your init system.

## Privacy

- Your ChatGPT session stays in the dot's own Chrome profile on your machine; this program never reads, copies or
  sends it anywhere. You sign in yourself. To see whether you are signed in, it reads only cookie names and creation
  times, never values.
- Chrome for the dot hears only `agentcall_rx_src` and speaks only into `agentcall_tx`. Each call checks the
  PipeWire links of Chrome's processes and hangs up (`dot_audio_not_isolated`) if anything else is linked, or if
  Chrome fell back to ALSA. Your own audio devices and defaults are never changed.
- No audio is written to disk; the call log holds times, results and levels only. `doctor` never prints the trunk
  file's contents.

## Limits, honestly

- The dot's voice is reached through ChatGPT's own web page, as you would use it, in a dedicated browser. If
  ChatGPT signs the profile out or shows its browser check ("Just a moment…"), calls end with `dot_not_ready` or
  `dot_blocked_by_cloudflare` until you run `scripts/agent-call login` again. That check is not bypassed, by design.
- If the page renames its call buttons, update `labels`.
- The phone app must be woken by push notifications. With push on, the Zadarma app on an iPhone rang with the phone
  locked and the app closed (2026-12-06: answered 12 s after dialing, against 4–5 s with the app open).
- One call at a time; all of the owner's extensions belong to one PBX.
- A dot calling by itself is not an official ChatGPT feature yet: "Calls initiated by your dot are planned for after
  launch" (learn.chatgpt.com/docs/dots/channels). You use your own account in your own browser; keep within OpenAI's
  terms.

## Telling your dot

`install.sh` puts the skill `call-owner` where the dot's local tasks find it. Then write to your dot, for example:

> You can now call me on my phone yourself, as my secretary. Call when something needs me now and a message is
> not enough: mail from a real person that needs my action today, a security alert, a deadline within two hours,
> or anything I asked you to call about. Once or twice a day, between 10:00 and 21:00, call just to talk. The
> skill `call-owner` on my computer says how. When I answer, greet me and say why you are calling; when we are
> done, hang up yourself. Please call me now to test (I am asking, so without `--initiative`).

## Tests

```
python3 -m unittest discover -s tests -v
```

Offline: a fake dot page in headless Chromium, a real Asterisk with an echo loop
(`AGENTCALL_TEST_ASTERISK_ROOT=~/.local/share/agentcall/asterisk-root` for an unpacked one), the whole service
with a fake dot, the installer and the doctor in a throwaway home. No registration, no calls.

## Pieces

| file | what it does |
|---|---|
| `agentcall/asterisk.py` | PJSIP config for the provider extension, dialplan, AMI: originate, answer, hang up, unregister |
| `agentcall/audiosocket.py` | Asterisk AudioSocket wire protocol, slin 8 kHz |
| `agentcall/pulse.py` | two PipeWire loopback cables and Pulse streams |
| `agentcall/bridge.py` | 20 ms frames both ways, the chime, loudness leveling, queue trimming |
| `agentcall/cdp.py`, `agentcall/dot.py` | Chrome over `--remote-debugging-pipe`; the dot page's state and call buttons by accessible name |
| `agentcall/service.py` | resident service, one call at a time, one idempotent finish |
| `agentcall/journal.py` | call log and the call rules |
| `agentcall/xvfb.py` | the invisible X display for the dot's Chrome |
| `agentcall/doctor.py`, `agentcall/installer.py` | `doctor` and `install` |
| `skills/call-owner/`, `codex/agentcall.rules`, `systemd/agentcall.service` | templates the installer renders for this checkout |
| `RESEARCH.md` | what exists today for reaching a dot's voice from a program |

## Credits

The call buttons' accessible names and the order of hanging up follow
[dot-phone-call](https://github.com/devhims/dot-phone-call) (MIT, © 2026 Himanshu Gupta); the two-bus audio
layout is after [mac-voice-bridge](https://github.com/josusanmartin/mac-voice-bridge) (MIT). No code of either is
copied here.

## License

MIT, see `LICENSE`.
