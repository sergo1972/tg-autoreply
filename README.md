# tg-autoreply

An always-on Telegram auto-responder for a job seeker's personal inbox.
It reads private messages from strangers, filters recruitment scams with a weighted rule engine,
and hands genuine messages to an AI agent ([Claude Code routines](https://code.claude.com/docs/en/routines)),
which writes the reply. Every reply is clearly marked as automatic.

Runs on a small Ubuntu VPS under systemd: no Docker, no database server, no desktop machine required.

> **RU.** Сервис автоответов в личке Telegram: ловит сообщения незнакомых, отсеивает скам
> по взвешенным правилам и будит Claude, который пишет ответ с пометкой «Автоответ».
> Работает на VPS под systemd, обновляется сам из этого репозитория.

## How it works

```mermaid
sequenceDiagram
    participant S as Stranger
    participant T as Telethon userbot (VPS)
    participant F as Scam filter
    participant C as Claude routine
    participant O as Owner (Telegram bot)

    S->>T: private message
    T->>F: score message (weights accumulate per chat)
    alt score ≥ 6
        F->>O: "Looks like a scam: reason"
    else
        T->>T: debounce 20 s (people write in bursts)
        T->>C: fire event: chat history + signed reply token
        C->>T: POST /reply {token, text}
        T->>T: checks: token, newer message, content block, rate limits
        T->>S: "Автоответ (…не на связи)" + reply
        C-->>O: POST /notify for calls, money, anything unclear
    end
```

- **Scam filter** (`rules.py`). Weighted signals collected from real fake-recruiter chats:
  requests for bank cards or SMS codes, "fill in this form" links, upfront fees, moving to other
  messengers, crypto arbitrage and so on. Scores add up across a conversation because a scam
  usually unfolds over 3–4 messages. 6+ points closes the chat; 3–5 makes the agent ask for a
  vacancy link and company tax ID first.
- **Agent boundary.** The agent never talks to Telegram directly. It gets an HMAC-signed token
  bound to one chat and one message (24 h) and can only call `/reply`, `/notify` or `/flag`.
  The server rejects replies containing phone or card numbers, replies to an outdated message
  (`409 newer_message`), and anything over the limits (5 replies per chat per day, 20 per hour).
- **No talking to bots.** Messages from bots are ignored. Templates that send you to a bot
  ("pick a time in @our_hr_bot") and automatic business greetings still reach the agent, but with a
  token that cannot reply: it can only notify the owner or flag a scam.
- **Chat lookup.** Send the bot a chat tag (`@username` or a `t.me/…` link) and the agent
  reads the conversation and sends back a short verdict: scam or not, why, and what to do next.
  If the agent is unavailable, the bot answers from the rule engine alone.
- **Human in charge.** If the owner writes in a chat himself, the bot stays silent there for 3 h
  after his last message (`TAKEOVER_HOURS`).
  Owner commands in the bot: `/status`, `/pause`, `/resume`, `/test`, `/again <chat> <note>`
  (ask the agent to add to its last reply), `/unscam`, `/ignore`, `/unignore`.
- **Resilience.** Events that fail to reach the agent are queued in SQLite and retried.

## Stack

Python 3.10+ · [Telethon](https://docs.telethon.dev/) (MTProto userbot) · aiohttp · SQLite ·
Telegram Bot API · Claude Code routines API · systemd (credentials, sandboxing, timers) ·
Caddy (automatic HTTPS).

## Repository layout

| Path | What |
|---|---|
| `tg_autoreply/core.py` | All logic, free of Telegram and HTTP: debounce, tokens, limits, commands |
| `tg_autoreply/rules.py` | Scam signals and weights, outgoing content blocklist |
| `tg_autoreply/__main__.py` | Wiring: Telethon client, bot long polling, HTTP API on 127.0.0.1:8787 |
| `tg_autoreply/store.py` | SQLite key-value store with TTLs, event counters, retry queue |
| `tests/test_core.py` | Scenario tests with fake Telegram, bot and agent |
| `deploy/` | Installer, systemd units, Caddy site, self-update script |

## Tests

```
python3 tests/test_core.py
```

No network and no Telegram account needed: the core is tested against in-memory fakes
(scam scenarios, debounce, tokens, limits, owner takeover, retries, `/again`).

## Deployment

```
sudo bash deploy/install.sh
```

The installer targets Ubuntu and follows a few rules:

- code in `/srv/tg-autoreply/releases/<timestamp>` with an atomic `current` symlink;
- a dedicated `nologin` system user; the Python venv is owned by a different user;
- secrets (Telegram API keys, bot token, routine token) live in `/etc/credstore`, root-only,
  and reach the process via systemd `LoadCredential=`, never through environment or git;
- the unit is sandboxed (`ProtectSystem=strict`, `PrivateTmp`, restricted address families, memory cap);
- Caddy exposes only `/reply`, `/notify`, `/flag`, `/health` over HTTPS.

### Self-update

`tg-autoreply-update.timer` checks this repository every 2 minutes. A new commit on `main` is
unpacked into a fresh release, tested, switched in and health-checked; if the service does not
come back, it rolls back to the previous release. The result is reported to the owner in Telegram.
Enable with `sudo tg-autoreply-setup autoupdate`.
