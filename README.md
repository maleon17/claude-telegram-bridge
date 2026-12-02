<div align="center">

# Claude Telegram Bridge

**Claude Code on your server, with Telegram as the remote control.**

[Install](#install-in-three-steps) · [Commands](#commands) · [Permission modes](#permission-modes) · [Several users](#letting-other-people-in) · [With other Telegram AI parts](#together-with-the-rest-of-telegram-ai) · [Troubleshooting](#troubleshooting)

Part of **[Telegram AI](https://github.com/maleon17/telegram-ai)** — Claude Code and Codex from Telegram, on your own subscription.

</div>

---

You write to a bot; Claude Code works on the machine where your projects live — with its shell, files and tools — and reports back in the chat. It runs on your Claude subscription (Pro, Max or Team) through the official Claude Code CLI, not on a metered API key.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img alt="You and the people you let in chat with the bot; the Claude Telegram Bridge on your server keeps one live Claude Code process per chat, each with its own login, working in your repos, shell and files; optionally it delegates to the Codex bridge and acts in your Telegram account through your userbot." src="docs/architecture-light.svg" width="860">
</picture>

Each chat keeps one long-lived Claude Code process, so a conversation is a real, resumable session rather than a string of separate requests.

When the operator installs the bundled `isolation/tools/session-title` at
`/opt/telegram-ai/tools/session-title`, Claude can name the current session.
The bridge includes stable title guidance in the process configuration and
adds a reminder to the user message on turn 2 and every tenth turn. `/sessions`
prefers a custom title, then Claude's title, then the first question, and can
show the last question alongside it. The answer footer shows the first eight
characters of the session ID.

## What you get

- **Real sessions** — `/new`, `/sessions`, `/resume`; sessions survive restarts.
- **Watch it work** — one message is edited live with Claude's current step and tool output; the answer arrives separately. For a batch of incoming attachments, one status message shows the completed/total count and becomes the turn's progress card.
- **Control from the phone** — model, effort, working folder and how much Claude may do without asking.
- **Approve or deny** — in the stricter modes a risky action waits for your decision: the bot shows the blocked command and three buttons (allow once, allow for the session, deny).
- **Files both ways** — photos and documents go in; results come back as attachments.
- **Voice messages** — transcribed with Gemini or local `faster-whisper` (optional).
- **Several users, separate Claude homes** — each with their own Claude login, sessions and usage.
- **Safe operations** — `/update` tests a new version before switching to it; restarts wait for running answers.

## Install in three steps

**You need:** a Linux server with `systemd` and Python 3, the [Claude Code CLI](https://claude.com/claude-code), a Claude subscription, and a bot token from BotFather. Use a Telegram ID lookup bot to find your numeric ID.

**1. Install the bot:**

```bash
git clone https://github.com/maleon17/claude-telegram-bridge.git ~/.claude-telegram-bridge
cd ~/.claude-telegram-bridge
./setup.sh
```

The installer checks your bot token with Telegram, asks for your Telegram ID and a service name, then installs and starts a systemd service. The token goes to `bridge.env` (mode `600`), never into the unit file. Re-running it is safe: an empty answer keeps the current value.

**2. Log in from Telegram.** Send any message to your bot. It answers with a login button: authorise Claude in the browser and paste the code back into the chat. Each chat has its own login — the bridge never touches the one in `~/.claude`.

**3. Start working.** Ask for something. Sending `/mode` first is a good idea: see [Permission modes](#permission-modes).

## Commands

| Command | What it does |
|---|---|
| `/new` | Start a new session |
| `/sessions` · `/resume <id>` | List recent sessions · continue one (ID or prefix) |
| `/status` | Session, model, mode, working folder, busy state |
| `/stop` | Interrupt the current work |
| `/compact` | Compact the current session's context |
| `/usage` | Tokens, cost and your account's limits |
| `/model [model]` | Show or choose the model: full ID or a short name like `opus`, `sonnet`, `default` |
| `/effort [level]` | Show or choose reasoning effort |
| `/mode <mode>` | Choose a [permission mode](#permission-modes) |
| `/approve` · `/approve session` · `/deny` | Text fallback for the buttons under a blocked-action message: allow once · allow for the rest of the session · refuse |
| `/workspace <path>` | Change the working folder |
| `/language en\|ru\|uk\|kk\|de` | Interface and persona language for this chat |
| `/voicelang uk\|ru\|en\|auto` | Language for voice-message transcription |
| `/persona` · `/persona reset` | Owner only: show or reset this chat's persona |
| `/login` | Log in again (for example after the session expired) |
| `/login jarvis` | Owner only: log in the ClaudeAsk worker account (default `~/.claude`; set `JARVIS_CLAUDE_CONFIG_DIR` to an absolute path to override) |
| `/restart` · `/update` | Owner only: safe restart · tested update from Git and restart |

New chats use the owner's current interface language, or English if the owner has not chosen one. A chat's own `/language` choice stays in effect.

When a recorded Claude login is within 48 hours of its refresh-token expiry, the bridge sends one reminder for that expiry to the person and, for another person's login, a copy to the owner. It also reports an already expired login. This check uses the bundled `isolation/tools/login-expiry` and requires that tenant tool to be installed.

## Permission modes

| Mode | Claude may… |
|---|---|
| `plan` | only read and plan — nothing is changed |
| `default` | read freely; anything risky waits for your approval |
| `acceptEdits` | edit files without asking; other risky actions wait for your approval |
| `bypass` | do anything without asking (`--dangerously-skip-permissions`) |

`bypass` is convenient precisely because humans apparently enjoy giving autonomous software shell access at 2 AM. Use it only in trusted chats on a host you can afford to lose.

When an action is blocked, the bot shows the command or tool input in a fenced code block and offers **Allow once**, **Allow for session**, and **Deny** buttons. `/approve`, `/approve session`, and `/deny` remain text fallbacks.

## Letting other people in

The owner manages access with `/whitelist` in a private chat. Its menu has **List**, **Add**, **Rejected**, and **Close**. Add accepts a numeric Telegram ID or a forwarded message, then asks for Member or Admin. Admin grants root-equivalent server privileges and requires a second confirmation. An unknown person messaging the bot triggers an owner notification at most once per day, with Member, Admin, and Reject buttons. Rejected requests stay blocked for 30 days and appear in the Rejected menu. New people should run `/login` to connect **their own** Claude subscription; nobody shares billing, sessions, or context.

Access is stored in `BRIDGE_PEOPLE_FILE` (default `/var/lib/telegram-people/people.json`) as `{"version":1,"people":{"<id>":{"added":"<iso>","added_by":"<id>","note":"","enabled":true,"rejected_until":null}}}`. The owner is always allowed. Roles are resolved through `tenant-role list`; they are not stored in this file. On first use, the bridge imports valid IDs from its existing `whitelist.txt` if `people.json` does not exist; it leaves the old file untouched. A read-only registry blocks changes and reports the error to the owner.

Every chat lives in `accounts/<chat_id>/`. On your own first use, your existing persona (`~/.claude/CLAUDE.md`), MCP servers and past sessions are copied in — your credentials are not. Removing someone asks whether to **keep data** or **erase data**, with an extra confirmation for erasure. Both choices revoke access, then call `tenant-provision lock` to expire an existing tenant account. Keeping data leaves that account and its files in place; adding the person again calls `tenant-provision unlock` and reuses the tenant. After a successful lock, erasing calls `tenant-erase`, which archives the tenant data before removing the Unix account; the core backup job retains the final archive for 30 days. If erasure fails, the bridge records a removal request for an administrator to retry.

> **Security:** when tenant isolation is off, users share the service's Linux user, and `bypass` gives Claude everything that user can do. Admin promotion through the bridge can grant root-equivalent access; restrict the owner chat and bot token accordingly.

## Tenant isolation (optional)

Set `BRIDGE_ISOLATION=on` to run every allowed private chat under its tenant Unix user, including the owner and admins. The code defaults to `off` until this is configured. `BRIDGE_ISOLATION_EXEMPT` accepts comma-separated Telegram IDs for emergency exceptions. Claude's bridge does not read `ISOLATED_TENANTS`; that setting belongs to the Codex bridge. To rebuild the registry from the legacy allowlist, remove or move `people.json` and restore the intended IDs in `whitelist.txt` before starting the bridge; the next load imports them.

For an ordinary isolated tenant, `/login delegate` and delegated turns use the **same Unix uid** as the main chat, with a separate `.claude-delegate` config and a shared workspace. The delegate's persona and MCP copies in `.exchange` are `persona.delegate.md` and `mcp.delegate.json`; the main chat uses `persona.md` and `mcp.json`.

This mode requires the root-owned `tenant-provision ensure|status|lock|unlock`, `tenant-run`, `tenant-role list|grant|revoke`, `tenant-erase`, and `tenant-backup` helpers and the `account-limits` and `list-sessions` tools. The [core isolation installer](https://github.com/maleon17/telegram-ai-core/tree/main/isolation) supplies the helpers, sudo rules, limits, firewall, and per-tenant disk and resource quotas. When `setup.sh` finds the required helpers, it offers to enable isolation; the default is off. Before enabling it, confirm that the owner ID appears in `tenant-role list` as an administrator. If `/var/lib/telegram-ai` exists, its mode must be `0711` so tenants and the relay can traverse it (`chmod 0711 /var/lib/telegram-ai`). Members run under restricted accounts; admins receive server-level sudo access. The default admin disk quota equals the member quota unless `ADMIN_DISK_QUOTA_KB` is configured in core. If provisioning fails, the selected chat cannot start a turn. Its `/workspace` is limited to its own `workspace/` and stored as a relative path.

For isolated tenants, the bridge keeps persona and MCP configuration in its `tenant_control/` directory (override with `BRIDGE_TENANT_CONTROL_DIR`) and restores readable copies in the tenant exchange before each Claude launch. It passes those copies through `--append-system-prompt-file`, `--mcp-config`, and `--strict-mcp-config`. The `send-telegram-file` MCP script is loaded from `BRIDGE_ISOLATED_MCP_DIR` (default `/opt/telegram-ai/mcp`) when installed. `WAKEUP_SIGNAL_DIR` is not passed into isolated processes, so background commands cannot self-report through that legacy signal path yet.

Incoming attachments go to `.exchange/inbox/`; agents place outgoing files in `.exchange/outbox/` and submit them through the MCP tool's `.exchange/queue/`, with replies in `.exchange/result/`. Requests are limited to 64 KB, captions to 1024 characters, and outgoing files to `TELEGRAM_FILE_MAX_BYTES`. Inbox files are kept for up to 24 hours and within a 500 MB total.

Voice messages and the audio tracks of isolated tenants' videos are transcribed with Gemini when `GEMINI_API_KEY` is set, then with local `faster-whisper` if available. Video transcription requires `ffmpeg`; without a Gemini key, it covers at most the first 20 minutes.
When the Codex bridge and the isolated `delegate-to-codex` MCP script are installed, Claude writes delegation requests through `.exchange/queue/` and receives replies in `.exchange/result/`. The bridge forwards only the `text` field to the Codex bridge for the tenant identified by the exchange directory. Delegation text is limited to 32,000 characters, with one outstanding request per tenant and a bounded global worker pool. If the peer bridge or script is absent, the tool is omitted.

### Brokered MCP for isolated tenants

The bridge can run owner-side MCP servers while an isolated tenant sees only a thin, root-owned `brokered_mcp_exchange_mcp.py` proxy. Install that script in `BRIDGE_ISOLATED_MCP_DIR`, then create bridge-owned, mode `0600` `mcp_servers.json` beside `bridge.py` (see `mcp_servers.example.json`). Entries are named servers with either `{"type":"stdio","command":"...","args":[],"env":{},"cwd":"..."}` or `{"type":"http","url":"http://127.0.0.1:PORT/mcp","headers":{}}`. Keep real commands, URLs, and secrets in this ignored file.

Grant a tenant access with bridge-owned, mode `0600` `tenant_control/<tenant_id>/mcp_grants.json`, for example `{"servers":{"example-stdio":{"tools":["*"]},"example-http":{"tools":["query_document"]}}}`. The bridge adds a proxy only when the grant, server definition, and installed script all exist. Each call goes through `.exchange/queue/mcpcall-<uuid>.json` and `.exchange/result/`; the bridge binds identity to the tenant directory, filters tool listings, and enforces grants on calls. Requests are limited to 64 KB, results to 256 KB, four outstanding calls per tenant, and 110 seconds on the bridge (120 seconds in the proxy). Server environment variables and HTTP headers stay in the bridge process.

For an admin's direct HTTP MCP grant, the bridge checks TCP reachability while building that process's MCP configuration and skips an unavailable endpoint for that start. The process log also emits one `turn-latency` line per turn with receive-to-write, first-event, and progress-card timings.

## Together with the rest of Telegram AI

The bridge is complete on its own. When other parts of [Telegram AI](https://github.com/maleon17/telegram-ai) are installed **on the same server**, they find each other automatically (each `setup.sh` records itself in a small registry under `~/.config/telegram-ai/`):

| Installed alongside | What it adds |
|---|---|
| **[Codex Telegram Bridge](https://github.com/maleon17/codex-telegram-bridge)** | Claude gets a `delegate_to_codex` tool: ask it to "check this with Codex", and it hands the task to Codex for the same Telegram user, waits for the answer and continues with it. That user needs an account on the Codex bot too. |
| **[ClaudeAsk](https://github.com/maleon17/claude-ask)** / **[CodexAsk](https://github.com/maleon17/codex-ask)** | If you own a userbot instance, Claude in *your* chat can act in your Telegram account: send messages, read a chat's history, manage groups and triggers. Nobody gets another person's account. The userbot assistant can also hand tasks to this bridge and get the answer back. |

For a relay running under a separate Unix user, set `BRIDGE_DELEGATE_DIR` to an
absolute path shared with the bridge. The installer must create `queue/`,
`result/`, and `final/` below it before the bridge starts. The relay writes
`queue/<uuid>.json`; the bridge writes the acceptance to `result/<uuid>.json`
and copies the completed answer to `final/<uuid>.json`. Use a shared group
(`telegram-relay`), mode `2770` on the directories, and mode `0660` on files.
The bridge does not create or change these directories. The bridge's local
delegation directories keep working in every case (the peer bridge uses them);
the shared directory is served in addition when the variable is set.

Changes in who owns which userbot are picked up on the next restart.

## Troubleshooting

| Symptom | What to check |
|---|---|
| The bot is silent | `journalctl -u claude-telegram-bridge -f`. A mistyped token shows up as repeated `getUpdates not ok`. |
| "Not logged in" | Send `/login` — each chat has its own Claude login |
| A login seems stuck | Send `/login` again; it restarts the flow |
| `/restart` fails | The sudoers rule `setup.sh` installed must match the service name, including `.service` |
| Odd formatting in the process log | Try Telegram's default theme; some custom themes render code blocks poorly |

## Operations

```bash
systemctl status claude-telegram-bridge    # is it running?
journalctl -u claude-telegram-bridge -f    # live log
./update.sh                                # tested update from Git (then /restart)
scripts/run_tests.sh                       # test suite
```

`/update` does the same from Telegram: it checks the new version in a temporary worktree, switches only if the tests pass, and restarts once running answers are delivered.

<details>
<summary><b>Large files: optional local Bot API server</b></summary>

Telegram's cloud Bot API limits bots to 20 MB downloads and 50 MB uploads. If you allowed it during `setup.sh`, `/update` can build Telegram's official [`telegram-bot-api --local`](https://github.com/tdlib/telegram-bot-api) server (loopback only, shared by all bots on the machine), which lifts the download limit and allows uploads up to 2,000 MB. It asks for `api_id`/`api_hash` from [my.telegram.org](https://my.telegram.org) in the chat and keeps them only in a mode-`600` file. Preview the installer without changing anything:

```bash
scripts/install-local-bot-api.sh --dry-run
```

Switching logs the bot out of the cloud API, which cannot be undone for about 10 minutes.

</details>

<details>
<summary><b>Delegating from scripts (<code>bridge_exec.py</code>)</b></summary>

`bridge_exec.py "<task>"` gives a task to the running bridge without going through Telegram and prints the final answer — handy for other agents or cron jobs on the same server. Owner only. Options: `--workspace`, `--resume <session>`, `--model`, `--effort`, `--timeout`, `--env KEY=VALUE` (a secret for this one turn only). The answer also appears in your chat, with a note on how to return to your own session.

</details>

<details>
<summary><b>Manual install and settings</b></summary>

Create `bridge.env` with mode `600`:

```dotenv
TELEGRAM_BOT_TOKEN=<token>
OWNER_ID=<numeric Telegram ID>
SERVICE_NAME=claude-telegram-bridge.service
CLAUDE_BIN=<path to claude>
```

Copy `claude-telegram-bridge.service.example` to `/etc/systemd/system/claude-telegram-bridge.service`, replace `__USER__`, `__HOME__`, `__INSTALL_DIR__`, `__ENV_FILE__` (absolute path to `bridge.env`) and `__PYTHON__` (`/usr/bin/python3`), then `sudo systemctl daemon-reload && sudo systemctl enable --now claude-telegram-bridge`.

`/restart` and `/update` need exactly one sudo rule (validate with `visudo -cf` before installing):

```text
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl restart claude-telegram-bridge.service
```

Optional `bridge.env` keys read by the bridge:

| Key | Purpose |
|---|---|
| `GEMINI_API_KEY` | Optional Gemini API key for speech transcription |
| `GEMINI_MODEL` | Speech transcription model; default `gemini-3.5-flash-lite` |
| `BRIDGE_PEOPLE_FILE` | Shared people registry; default `/var/lib/telegram-people/people.json` |
| `BRIDGE_ISOLATION` | Set to `on` after installing the core tenant helpers; code default is `off` |
| `BRIDGE_DELEGATE_DIR` | Shared relay delegation directory; `setup.sh` sets it when the directory exists and the service user belongs to `telegram-relay` |
| `BRIDGE_ISOLATION_EXEMPT` | Comma-separated IDs exempt from isolation |
| `BRIDGE_TENANT_PROVISION`, `BRIDGE_TENANT_RUN` | Override root helper paths, primarily for tests |
| `BRIDGE_TENANT_CONTROL_DIR`, `BRIDGE_ISOLATED_MCP_DIR` | Bridge-owned tenant policy and installed tenant MCP script directories |
| `BRIDGE_WORKDIR`, `BRIDGE_STATE_FILE` | Default workspace and persistent state path |
| `TELEGRAM_API_URL`, `TELEGRAM_FILE_MAX_BYTES` | Bot API endpoint and outgoing file size limit |
| `TELEGRAM_GET_FILE_TIMEOUT_S`, `TELEGRAM_SEND_TIMEOUT_S` | Bot API file download and send timeouts |
| `TELEGRAM_BOT_API_UNIT`, `TELEGRAM_BOT_API_ENV_FILE` | Local Bot API service and its environment file for `/update` setup |
| `JARVIS_CLAUDE_CONFIG_DIR` | ClaudeAsk worker login directory for `/login jarvis` |
| `CODEX_TELEGRAM_BRIDGE_DIR` | Peer bridge directory when automatic discovery fails |

Unattended install: every `setup.sh` question can be answered through the environment — `BOT_TOKEN`, `OWNER_ID`, `SERVICE_NAME`, `LOCAL_BOT_API_SETUP=y|n`, `INSTALL_VOICE=y|n`, `ENABLE_ISOLATION=y|n`, `ASSUME_YES=1`. `TENANT_HELPER_DIR` overrides the installer's helper detection directory (default `/usr/local/sbin`); `RELAY_BRIDGE_DIR` overrides the shared Claude relay directory (default `/var/lib/telegram-ai/relay/_bridge/claude`). With no terminal, isolation stays off unless `ENABLE_ISOLATION=y` is set.

The test suite runs extra cross-project checks when `~/.telegram-ai-core`, `~/.claude-ask` and `~/.codex-ask` exist (the same names without the leading dot also work) (override with `TELEGRAM_AI_CORE_DIR`, `CLAUDE_JARVIS_DIR`, `CODEX_JARVIS_DIR`) and skips them otherwise.

</details>

## License

MIT, see [LICENSE](LICENSE). `telegram_format.py` is adapted from [hermes-agent](https://github.com/NousResearch/hermes-agent) (MIT, Copyright (c) 2025 Nous Research).
