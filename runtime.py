import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import urllib.parse
import urllib.error
import uuid
import glob
import hashlib
from strings import current_language
import stat
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from telegram_format import format_message, strip_mdv2, escape_mdv2
from delegate_to_codex_mcp import codex_bridge_dir
from telegram_actions_link import SERVER_NAME as TELEGRAM_ACTIONS_SERVER, resolve_binding
import people

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER_ID = os.environ["OWNER_ID"]
WORKDIR = os.environ.get("BRIDGE_WORKDIR") or os.path.expanduser("~")
STATE_FILE = os.environ.get(
    "BRIDGE_STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"),
)
STATE_INSTANCE_NAME = os.path.splitext(os.path.basename(STATE_FILE))[0]
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", os.path.expanduser("~/.local/bin/claude"))
BRIDGE_ISOLATION = os.environ.get("BRIDGE_ISOLATION", "off")
BRIDGE_TENANT_PROVISION = os.environ.get("BRIDGE_TENANT_PROVISION", "/usr/local/sbin/tenant-provision")
BRIDGE_TENANT_RUN = os.environ.get("BRIDGE_TENANT_RUN", "/usr/local/sbin/tenant-run")
_tenant_cache = {}
_tenant_cache_lock = threading.Lock()
_mcp_probe_cache = {}
_mcp_probe_pending = {}
_mcp_probe_logged = {}
_mcp_probe_lock = threading.Lock()
_MCP_PROBE_TIMEOUT = 1.5
_MCP_PROBE_TTL = 20


class TenantUnavailable(RuntimeError):
    """The isolated tenant cannot be provisioned or run."""


def tenant_identity(chat_id):
    value = str(chat_id)
    return (value.removeprefix("delegate:"), "delegate" if value.startswith("delegate:") else "main")


def tenant_target(chat_id):
    """Map a state key to its provision kind and tenant-run product."""
    _, slot = tenant_identity(chat_id)
    if slot == "main":
        return "main", "bridge"
    return "main", "delegate"


def tenant_isolated(chat_id):
    tenant_id, _ = tenant_identity(chat_id)
    exempt = {part.strip() for part in os.environ.get("BRIDGE_ISOLATION_EXEMPT", "").split(",")}
    return BRIDGE_ISOLATION == "on" and tenant_id not in exempt and people.is_allowed(tenant_id)


def tenant_control_dir(chat_id):
    tenant_id, kind = tenant_identity(chat_id)
    if not tenant_id.isdecimal():
        raise ValueError("invalid tenant id")
    root = os.environ.get("BRIDGE_TENANT_CONTROL_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tenant_control")
    base = os.path.join(root, tenant_id)
    directory = os.path.join(base, "delegate") if kind == "delegate" else base
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(base, 0o700)
    os.chmod(directory, 0o700)
    return directory


def tenant_persona_path(chat_id):
    return os.path.join(tenant_control_dir(chat_id), "persona.md")


def tenant_mcp_path(chat_id):
    return os.path.join(tenant_control_dir(chat_id), "mcp.json")


def session_title_prompt_path(chat_id):
    """Stage the ordinary chat's (static) title guidance in bridge control storage."""
    path = os.path.join(tenant_control_dir(chat_id), "session-title.md")
    _atomic_control_write(path, with_session_title_guidance("").encode("utf-8"), 0o600)
    return path


def remove_tenant_control(tenant_id):
    """Delete the bridge-side control directory (persona, MCP grants) of a person whose data was erased."""
    tenant_id = str(tenant_id)
    if not tenant_id.isdecimal():
        return False
    root = os.environ.get("BRIDGE_TENANT_CONTROL_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "tenant_control")
    base = os.path.join(root, tenant_id)
    if os.path.islink(base) or not os.path.isdir(base):
        return False
    shutil.rmtree(base, ignore_errors=True)
    return True


def _atomic_control_write(path, contents, mode):
    """Replace a control or exchange file only when its bytes or mode differ."""
    # The target may be a file the tenant controls (the exchange copy): never block on a FIFO, never follow a
    # link, and never read more than the expected size into memory.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_size == len(contents)
                    and hashlib.sha256(handle.read(len(contents) + 1)).digest() == hashlib.sha256(contents).digest()):
                if stat.S_IMODE(info.st_mode) != mode:
                    os.fchmod(handle.fileno(), mode)
                return
    except (FileNotFoundError, OSError):
        pass
    fd, temporary = tempfile.mkstemp(prefix=".bridge-control-", dir=os.path.dirname(path))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _direct_http_reachable(url):
    """Probe a direct HTTP server's TCP endpoint without exposing its URL in errors."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else {"http": 80, "https": 443}.get(parsed.scheme)
    except ValueError:
        return False, "invalid URL port"
    if parsed.scheme not in ("http", "https") or not host or not port:
        return False, "invalid HTTP endpoint"

    key = (host, port)
    with _mcp_probe_lock:
        cached = _mcp_probe_cache.get(key)
        if cached and cached[2] > time.monotonic():
            return cached[0], cached[1]
        pending = _mcp_probe_pending.get(key)
        if pending is None:
            pending = threading.Event()
            _mcp_probe_pending[key] = pending
            probe = True
        else:
            probe = False
    if not probe:
        if not pending.wait(_MCP_PROBE_TIMEOUT):
            return False, "connection check timed out"
        with _mcp_probe_lock:
            cached = _mcp_probe_cache.get(key)
            return (cached[0], cached[1]) if cached else (False, "connection check failed")

    reachable, reason = False, "TCP connection failed"
    try:
        with socket.create_connection(key, timeout=_MCP_PROBE_TIMEOUT):
            reachable, reason = True, ""
    except (TimeoutError, socket.timeout):
        reachable, reason = False, "connection timed out"
    except ConnectionRefusedError:
        reachable, reason = False, "connection refused"
    except socket.gaierror:
        reachable, reason = False, "DNS lookup failed"
    except OSError:
        reachable, reason = False, "TCP connection failed"
    except Exception:
        reachable, reason = False, "connection check failed"
    finally:
        with _mcp_probe_lock:
            _mcp_probe_cache[key] = (reachable, reason, time.monotonic() + _MCP_PROBE_TTL)
            _mcp_probe_pending.pop(key, None)
            pending.set()
    return reachable, reason


def _log_unreachable_mcp(name, reason):
    with _mcp_probe_lock:
        now = time.monotonic()
        if _mcp_probe_logged.get(name, 0) > now:
            return
        _mcp_probe_logged[name] = now + _MCP_PROBE_TTL
    print(f"MCP server {name} unreachable, skipped for this start: {reason}", flush=True)


def _isolated_mcp_servers(chat_id):
    """Single allowlist for isolated tenant MCP servers."""
    directory = os.environ.get("BRIDGE_ISOLATED_MCP_DIR", "/opt/telegram-ai/mcp")
    script = os.path.join(directory, "send_telegram_file_mcp.py")
    servers = {}
    if not os.path.isfile(script):
        print(f"Isolated file MCP unavailable: {script}", flush=True)
    else:
        servers["send-telegram-file"] = {"type": "stdio", "command": "/usr/bin/python3",
                                         "args": [script], "env": {}}
    delegate_script = os.path.join(directory, "delegate_to_codex_exchange_mcp.py")
    if os.path.isfile(delegate_script) and codex_bridge_dir() is not None:
        servers["delegate-to-codex"] = {"type": "stdio", "command": "/usr/bin/python3",
                                        "args": [delegate_script], "env": {}}
    else:
        print("Isolated Codex delegation unavailable: MCP script or peer bridge missing", flush=True)
    broker_script = os.path.join(directory, "brokered_mcp_exchange_mcp.py")
    from tenant_mcp_broker import server_definitions, tenant_grants, direct_definition, SERVER_RE
    tenant_id, _ = tenant_identity(chat_id)
    grants = tenant_grants(tenant_id)
    if grants:
        definitions = server_definitions()
        info = ensure_tenant(chat_id, tenant_target(chat_id)[0])
        admin = info.get("role") == "admin"
        for name, grant in grants.items():
            if not (isinstance(name, str) and SERVER_RE.fullmatch(name) and name in definitions and name not in servers):
                continue
            if isinstance(grant, dict) and grant.get("direct") is True:
                # Administrators only: the server runs inside the tenant itself (own network and secrets, e.g. a
                # phone-control MCP that returns screenshots), so it is not proxied through the bridge.
                direct = direct_definition(definitions[name]) if admin else None
                if direct:
                    if direct["type"] == "http":
                        reachable, reason = _direct_http_reachable(direct["url"])
                        if not reachable:
                            _log_unreachable_mcp(name, reason)
                            continue
                    servers[name] = direct
            elif os.path.isfile(broker_script):
                servers[name] = {"type": "stdio", "command": "/usr/bin/python3", "args": [broker_script],
                                 "env": {"BROKERED_SERVER": name, "TENANT_EXCHANGE_DIR": info["exchange"]}}
    return servers


def ensure_tenant_control(chat_id):
    persona = tenant_persona_path(chat_id)
    if not os.path.exists(persona):
        language = current_language.get()
        template = "personality.example.md" if language == "ru" else f"personality.example.{language}.md"
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)), template)
        with open(source, "rb") as handle:
            contents = handle.read()
        _atomic_control_write(persona, contents, 0o600)
        _write_default_persona_marker(tenant_control_dir(chat_id), contents)
    _ensure_tenant_workspace_rules(tenant_control_dir(chat_id), persona, control=True)
    servers = _isolated_mcp_servers(chat_id)
    with open(persona, "r", encoding="utf-8") as handle:
        content = handle.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise TenantUnavailable("isolated persona exceeds 1 MiB")
    marker = os.path.join(tenant_control_dir(chat_id), ".persona_default_sha256")
    try:
        with open(marker, "r", encoding="ascii") as handle:
            was_default = handle.read(66).strip() == hashlib.sha256(content.encode("utf-8")).hexdigest()
    except (OSError, UnicodeError):
        was_default = False
    updated = content
    if "send-telegram-file" in servers:
        if FILE_SEND_AGENTS_MARKER not in content and not (
                "CLAUDE_TELEGRAM_OUTBOX" in content and "send_telegram_file" in content):
            updated = content.rstrip() + "\n\n" + FILE_SEND_AGENTS_SECTION + "\n"
    elif "\n\n" + FILE_SEND_AGENTS_SECTION + "\n" in content:
        updated = content.replace("\n\n" + FILE_SEND_AGENTS_SECTION + "\n", "\n")
    if updated != content:
        contents = updated.encode("utf-8")
        _atomic_control_write(persona, contents, 0o600)
        if was_default:
            _write_default_persona_marker(tenant_control_dir(chat_id), contents)
    mcp = (json.dumps({"mcpServers": servers},
                      ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_control_write(tenant_mcp_path(chat_id), mcp, 0o600)


def stage_tenant_control(chat_id):
    """Restore the tenant-readable copies before each isolated Claude turn."""
    ensure_tenant_control(chat_id)
    kind, _ = tenant_target(chat_id)
    info = ensure_tenant(chat_id, kind)
    exchange, role = info["exchange"], info.get("role", "member")
    suffix = ".delegate" if tenant_identity(chat_id)[1] == "delegate" else ""
    for source, name in ((tenant_persona_path(chat_id), f"persona{suffix}.md"),
                         (tenant_mcp_path(chat_id), f"mcp{suffix}.json")):
        with open(source, "rb") as handle:
            data = handle.read()
        if name.startswith("persona"):
            # The fixed runtime note is added to the staged copy only, never to the stored persona.
            data = with_session_title_guidance(with_isolation_note(data.decode("utf-8"), role)).encode("utf-8")
        _atomic_control_write(os.path.join(exchange, name), data, 0o644)
    return exchange


def ensure_tenant(chat_id, kind="main"):
    tenant_id, _ = tenant_identity(chat_id)
    if tenant_isolated(chat_id):
        kind = tenant_target(chat_id)[0]
    key = (tenant_id, kind)
    with _tenant_cache_lock:
        if key in _tenant_cache:
            return _tenant_cache[key]
    try:
        result = subprocess.run(
            ["sudo", "-n", BRIDGE_TENANT_PROVISION, "ensure", tenant_id, "--kind", kind],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode:
            raise ValueError((result.stderr or result.stdout).strip() or f"exit {result.returncode}")
        data = json.loads(result.stdout)
        if (str(data.get("id")) != tenant_id or data.get("kind") != kind
                or not isinstance(data.get("home"), str)
                or not isinstance(data.get("exchange"), str)
                or not isinstance(data.get("uid"), int)
                or not os.path.isabs(data["home"]) or not os.path.isabs(data["exchange"])):
            raise ValueError("invalid tenant-provision response")
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError) as exc:
        raise TenantUnavailable(f"tenant {tenant_id} ({kind}): {exc}") from exc
    with _tenant_cache_lock:
        _tenant_cache[key] = data
    return data


def tenant_run_argv(chat_id, kind, cwd="workspace", env=None, command="claude", args=()):
    tenant_id, _ = tenant_identity(chat_id)
    product = "bridge"
    if tenant_isolated(chat_id):
        kind, product = tenant_target(chat_id)
    ensure_tenant(chat_id, kind)
    if command == "claude" and tenant_isolated(chat_id):
        exchange = stage_tenant_control(chat_id)
        suffix = ".delegate" if tenant_identity(chat_id)[1] == "delegate" else ""
        args = ("--append-system-prompt-file", os.path.join(exchange, f"persona{suffix}.md"),
                "--mcp-config", os.path.join(exchange, f"mcp{suffix}.json"),
                "--strict-mcp-config", *args)
    argv = ["sudo", "-n", BRIDGE_TENANT_RUN, tenant_id, "--kind", kind,
            "--product", product, "--cwd", cwd]
    allowed = {"CHAT_ID", "INSTANCE_ID", "TOPIC_ID", "EXCLUDE_MSG_ID",
               "CLAUDE_TELEGRAM_OUTBOX", "MAX_THINKING_TOKENS"}
    for key, value in (env or {}).items():
        if key not in allowed and not re.fullmatch(r"DISABLE_[A-Z_]+", key):
            raise TenantUnavailable(f"tenant-run environment key denied: {key}")
        argv.extend(("--env", f"{key}={value}"))
    return argv + ["--", command, *args]


def tenant_tool_json(chat_id, kind, command, args=(), cwd="workspace"):
    argv = tenant_run_argv(chat_id, kind, cwd=cwd, command=command, args=args)
    try:
        result = subprocess.run(argv, cwd="/", env={"PATH": "/usr/bin:/bin"},
                                capture_output=True, text=True, timeout=35)
        # `claude auth status` answers a logged-out account with a non-zero exit AND valid JSON on stdout;
        # that is a normal answer, unlike a tenant-run refusal (non-zero exit, empty stdout, reason on stderr).
        auth_status = command == "claude" and tuple(args) == ("auth", "status")
        if result.returncode and not (auth_status and result.stdout.strip()):
            raise ValueError((result.stderr or result.stdout).strip() or f"exit {result.returncode}")
        data = json.loads(result.stdout)
        if command == "list-sessions" and (
            not isinstance(data, dict) or not isinstance(data.get("sessions"), list)
            or any(not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) for key in ("id", "mtime", "preview"))
                for item in data["sessions"])
        ):
            raise ValueError("invalid list-sessions response")
        if command == "account-limits" and (
            not isinstance(data, dict) or not isinstance(data.get("lines"), list)
            or any(not isinstance(line, str) for line in data["lines"])
        ):
            raise ValueError("invalid account-limits response")
        if command == "claude" and args == ("auth", "status") and (
            not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool)
        ):
            raise ValueError("invalid auth status response")
        return data
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError) as exc:
        raise TenantUnavailable(f"tenant tool {command}: {exc}") from exc
SERVICE_NAME = os.environ.get("SERVICE_NAME")  # this instance's own systemd unit, for /restart
PROJECTS_DIR = os.path.join(
    os.path.expanduser("~/.claude/projects"), WORKDIR.replace("/", "-")
)

def env_positive_int(name, default):
    """Read a positive integer setting, retaining a safe default on errors."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"Ignoring invalid {name}; using {default}", flush=True)
        return default
    if value <= 0:
        print(f"Ignoring non-positive {name}; using {default}", flush=True)
        return default
    return value


def telegram_api_config(value):
    """Return the normalized Bot API root and whether it is a local server."""
    root = (value or "https://api.telegram.org").strip().rstrip("/")
    parsed = urlsplit(root)
    if not parsed.scheme or not parsed.netloc:
        raise SystemExit("claude-telegram-bridge: TELEGRAM_API_URL must be an absolute URL")
    return root, bool(value and (parsed.hostname or "").lower() != "api.telegram.org")


TELEGRAM_API_URL, LOCAL_BOT_API = telegram_api_config(os.environ.get("TELEGRAM_API_URL"))
API_BASE = f"{TELEGRAM_API_URL}/bot{BOT_TOKEN}"
FILE_API_BASE = f"{TELEGRAM_API_URL}/file/bot{BOT_TOKEN}"
EDIT_THROTTLE_S = 1.3
# Same Braille frame set as jarvis-ask's THINKING_SPINNER_FRAMES (claude_ask.py)
# -- a purely cosmetic "still alive" cue for the live-progress message (see
# _flush_draft), advanced at most once per EDIT_THROTTLE_S/spinner-ticker tick,
# nowhere near the ~0.5s dedicated-timer cadence that got jarvis-ask's account
# banned from a group once -- this only ever rides on the same throttled edit
# calls that already existed, never a faster loop of its own.
THINKING_SPINNER_FRAMES = "⠋⠙⠚⠞⠖⠦⠴⠲⠳⠓"
MAX_MSG_LEN = 4000
COST_WARNING_USD = 100.0  # one-time per-session heads-up, see add_usage()
RICH_MAX_CHARS = 32000  # Bot API 10.1 cap is 32768; leave headroom.

# Per-instance uploads dir, derived from STATE_FILE so the two bridge
# instances (different bot tokens) never share incoming-file storage.
UPLOADS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(STATE_FILE)),
    "uploads_" + os.path.splitext(os.path.basename(STATE_FILE))[0],
)

IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
MAX_PHOTO_BYTES = 10 * 1024 * 1024
# This bridge has one document limit for both incoming and outgoing files, so
# use one explicit setting instead of two potentially divergent limits.
MAX_DOCUMENT_BYTES = env_positive_int(
    "TELEGRAM_FILE_MAX_BYTES",
    (2000 if LOCAL_BOT_API else 20) * 1024 * 1024,
)
TELEGRAM_CLOUD_FILE_MAX_BYTES = 20 * 1024 * 1024
GET_FILE_TIMEOUT_S = env_positive_int(
    "TELEGRAM_GET_FILE_TIMEOUT_S", 600 if LOCAL_BOT_API else 20,
)
SEND_TIMEOUT_S = env_positive_int(
    "TELEGRAM_SEND_TIMEOUT_S", 600 if LOCAL_BOT_API else 60,
)
FILE_PATH_RE = re.compile(r"(/(?:[\w.\-]+/)+[\w.\-]+)")
FILE_PATH_EXTENSIONS = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "pdf", "zip", "tar",
    "gz", "txt", "md", "csv", "json", "py", "js", "ts", "html", "mp3",
    "mp4", "wav", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
})

# chat_id -> {"proc", "signature", "reader_thread", "last_activity",
# "original_prompt"} for that chat's PERSISTENT `claude --input-format=
# stream-json` process (2026-08-18 migration off spawn-per-message -- see
# _ensure_chat_process/_chat_reader_loop). Only 2 real users on this
# instance (owner + father), so holding one live process per chat
# indefinitely is cheap and buys back the per-message CLI cold-start
# (~6s measured) and MCP reconnect churn spawn-per-message paid every
# single turn, plus fixes background-task notifications structurally
# (confirmed live: a backgrounded Bash/Agent task's completion arrives as
# a spontaneous new stream event on the SAME open stdout, no new stdin
# message needed -- the old WAKEUP_SIGNAL_DIR file-signal convention
# below was a workaround for exactly this gap and is no longer load-
# bearing, kept only as a harmless legacy fallback).
chat_procs = {}
chat_procs_lock = threading.Lock()
# Reap a chat's persistent process after this long with no activity --
# not for cost (RAM is not the constraint here), just hygiene against an
# unbounded number of long-idle MCP connections/fds piling up forever.
CHAT_PROC_IDLE_TIMEOUT_S = 6 * 3600
# chat_ids with a turn currently in flight (guards against overlapping
# --resume calls onto the same session).
busy_chats = set()
# Deferred restart (see _restart_watcher_loop): once `draining` is set no new
# turn or message is accepted. `intake_lock` makes "is the bridge idle?" +
# "start draining" atomic relative to accepting a message or starting a turn.
draining = threading.Event()
intake_lock = threading.RLock()
# Per-chat serial processing of incoming messages (downloads, transcription,
# commands) off the getUpdates thread: chat_id -> deque of messages, plus the
# set of chats whose intake worker is currently running.
intake_queues = {}
intake_active = set()
# Local-mode attachment status is shared by the chat's intake queue and its
# eventual turn.  All fields and pending IDs are guarded by the same lock.
attachment_statuses = {}
pending_progress_msg_ids = {}
pending_progress_lock = threading.Lock()
latest_user_message_ids = {}
latest_user_message_lock = threading.Lock()


def remember_user_message(chat_id, message_id):
    with latest_user_message_lock:
        key = str(chat_id)
        latest_user_message_ids[key] = max(message_id, latest_user_message_ids.get(key, 0))


def latest_user_message_id(chat_id):
    with latest_user_message_lock:
        return latest_user_message_ids.get(str(chat_id), 0)
# Mutable box so the restart-watcher background thread (see
# _restart_watcher_loop) can read main()'s current getUpdates offset
# without needing it passed in explicitly.
current_offset = [0]

# Guards every read-modify-write on the shared `state` dict + its on-disk
# save. Without this, two chats messaging concurrently could each load,
# mutate, and save `state` in an interleaved order, silently losing one
# side's update (last writer wins on the whole file, not just their key).
state_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Multi-tenant accounts: each chat, including OWNER_ID, gets an isolated
# CLAUDE_CONFIG_DIR.  The owner's first account creation migrates their live
# persona/MCP configuration and seeds its own OAuth credentials.
# ---------------------------------------------------------------------------

WHITELIST_FILE = os.path.join(
    os.path.dirname(os.path.abspath(STATE_FILE)), "whitelist.txt"
)
RESTART_SIGNAL_FILE = STATE_FILE + ".restart_signal"
EXTERNAL_REQUEST_FILE = os.environ.get(
    "BRIDGE_EXTERNAL_REQUEST_FILE",
    os.path.join(
        os.path.dirname(os.path.abspath(STATE_FILE)),
        f"external_request_{STATE_INSTANCE_NAME}.json",
    ),
)
# bridge_exec.py writes one file per request here (keyed by a unique
# request_id) and waits for the matching file in EXTERNAL_RESULT_DIR, so
# concurrent callers can never overwrite or read each other's request/result.
# EXTERNAL_REQUEST_FILE is still accepted as a legacy single-request channel.
EXTERNAL_REQUEST_DIR = EXTERNAL_REQUEST_FILE + ".d"
EXTERNAL_RESULT_DIR = os.path.join(
    os.path.dirname(os.path.abspath(STATE_FILE)),
    f"external_result_{STATE_INSTANCE_NAME}.d",
)
ACCOUNTS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(STATE_FILE)), "accounts"
)
DELEGATED_ACCOUNTS_DIR = os.path.join(ACCOUNTS_DIR, "delegated")
FILE_SEND_QUEUE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "file_send_queue"
)
FILE_SEND_RESULT_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "file_send_result"
)
FILE_SEND_MAX_CAPTION_CHARS = 1024
ISOLATION_NOTE = """
## Среда выполнения

Ты работаешь в изолированной среде под отдельным непривилегированным пользователем.
`sudo`, установка пакетов через `apt`/`dpkg` и любое повышение прав здесь недоступны:
это штатное ограничение, а не ошибка. Нужные инструменты ставь в пользовательское
пространство: `pip install --user` или виртуальное окружение (`python3 -m venv`),
`npm` с префиксом в домашней папке, готовые бинарники в `~/.local/bin`. Если без
системного пакета не обойтись, не пытайся обойти ограничение, а скажи пользователю,
что такой пакет должен поставить владелец сервера.
""".strip()


ADMIN_ISOLATION_NOTE = """
## Среда выполнения

Ты работаешь как администратор сервера под отдельным пользователем с `sudo` без пароля.
Серверные операции (перезапуск служб, чтение журналов, установка пакетов) выполняй через
`sudo` осознанно: сначала выясни, что именно изменится, и не делай разрушающих действий
без явной просьбы пользователя. Домашняя папка основного пользователя сервера и файлы
других тенантов закрыты обычными правами: заходи туда через `sudo` и только когда этого
требует задача.
""".strip()


def with_isolation_note(text, role="member"):
    """Persona text as the isolated agent sees it: the stored persona plus the fixed runtime note for its role."""
    note = ADMIN_ISOLATION_NOTE if role == "admin" else ISOLATION_NOTE
    if note in text:
        return text
    return text.rstrip() + "\n\n" + note + "\n"


FILE_SEND_AGENTS_MARKER = "## Отправка файлов в Telegram"
FILE_SEND_AGENTS_SECTION = """
## Отправка файлов в Telegram

Чтобы отправить пользователю готовый документ, сначала создай или скопируй его
в каталог из переменной `CLAUDE_TELEGRAM_OUTBOX`, затем вызови MCP-тул
`send_telegram_file` с абсолютным путём к файлу и, при необходимости, `caption`.
Не пытайся искать или использовать токен Telegram: этот тул отправляет файл
только в текущий чат и не раскрывает секреты бота.
""".strip()

SESSION_TITLE_MARKER = "## Название сессии"
SESSION_TITLE_SECTION = """
## Название сессии

После первого содержательного обмена задай сессии название командой
`/opt/telegram-ai/tools/session-title "<3-7 слов, суть темы>"`.
Когда тема существенно сменилась или название устарело (например, «приветствие»),
вызови команду снова с новым названием. Не упоминай это пользователю и не делай
отдельного шага ради этого.
""".strip()
# The periodic reminder travels as a separate block of the user message, never in the system prompt: a changing
# system prompt would restart the persistent Claude process and invalidate the whole prompt cache. The sentinel lets
# the session list ignore it.
SESSION_TITLE_NOTE_OPEN = "<bridge-note>"
SESSION_TITLE_REMINDER = "Проверь название сессии и обнови его, если тема изменилась или названия ещё нет."
SESSION_TITLE_NOTE = SESSION_TITLE_NOTE_OPEN + SESSION_TITLE_REMINDER + "</bridge-note>"
MID_TURN_NOTE = ("<bridge-note>Это сообщение пользователь отправил, пока ты ещё работал над предыдущим "
                 "ответом; твоего ответа он на момент отправки не видел. Считай его продолжением своего "
                 "предыдущего сообщения, а не реакцией на твой ответ. Не упоминай эту пометку.</bridge-note>")


def with_session_title_guidance(text):
    """Add the one stable title section (idempotent)."""
    if SESSION_TITLE_MARKER not in text:
        text = text.rstrip() + "\n\n" + SESSION_TITLE_SECTION + "\n"
    return text

# One-time guidance appended to every non-owner persona: keep work out of the
# shared home directory, and tidy up only what the agent itself created.
WORKSPACE_RULES = {
    "ru": """
## Рабочая папка

Не складывай файлы прямо в домашнюю директорию. Если твоя текущая рабочая
папка — не домашняя директория, работай в ней. Иначе для каждой задачи или
проекта используй отдельную папку: ту, что назвал пользователь, или уже
существующую папку проекта; если такой нет — создай
`~/projects/<короткое-имя>` и работай там.

Если в домашней директории остались файлы, которые ты сам создал раньше (ты
точно знаешь это из своей истории или памяти), при случае перенеси их в папку
соответствующего проекта и сообщи пользователю, что и куда перенёс. Чужие
файлы, репозитории, скрытые файлы (имя начинается с точки) и всё, в чём не
уверен, не трогай — спроси пользователя.
""".strip(),
    "en": """
## Working folder

Do not drop files directly into the home directory. If your current working
directory is not the home directory, work there. Otherwise use a separate
folder for each task or project: the one the user named or an existing project
folder; if there is none, create `~/projects/<short-name>` and work there.

If the home directory still holds files you created earlier yourself (you know
this for certain from your own history or memory), move them into the matching
project folder when convenient and tell the user what went where. Do not touch
other people's files, repositories, hidden files (names starting with a dot)
or anything you are unsure about — ask the user.
""".strip(),
    "uk": """
## Робоча папка

Не складай файли прямо в домашню директорію. Якщо твоя поточна робоча папка —
не домашня директорія, працюй у ній. Інакше для кожного завдання чи проєкту
використовуй окрему папку: ту, яку назвав користувач, або вже наявну папку
проєкту; якщо такої немає — створи `~/projects/<коротка-назва>` і працюй там.

Якщо в домашній директорії залишилися файли, які ти сам створив раніше (ти
точно знаєш це зі своєї історії чи пам'яті), за нагоди перенеси їх у папку
відповідного проєкту й повідом користувачеві, що і куди перенесено. Чужі
файли, репозиторії, приховані файли (назва починається з крапки) і все, у чому
не впевнений, не чіпай — запитай користувача.
""".strip(),
    "kk": """
## Жұмыс бумасы

Файлдарды тікелей үй каталогына салма. Егер ағымдағы жұмыс бумаң үй каталогы
болмаса, сонда жұмыс істе. Әйтпесе әр тапсырма немесе жоба үшін бөлек буманы
қолдан: пайдаланушы атаған немесе бұрыннан бар жоба бумасын; ондай бума
болмаса, `~/projects/<қысқа-атау>` бумасын жасап, сонда жұмыс істе.

Егер үй каталогында бұрын өзің жасаған файлдар қалса (мұны өз тарихыңнан
немесе жадыңнан нақты білесің), реті келгенде оларды тиісті жоба бумасына
көшіріп, пайдаланушыға нені қайда көшіргеніңді айт. Бөтен файлдарға,
репозиторийлерге, жасырын файлдарға (атауы нүктеден басталады) және сенімді
емес нәрсенің бәріне тиіспе — пайдаланушыдан сұра.
""".strip(),
    "de": """
## Arbeitsordner

Lege Dateien nicht direkt im Home-Verzeichnis ab. Wenn dein aktuelles
Arbeitsverzeichnis nicht das Home-Verzeichnis ist, arbeite dort. Andernfalls
nutze für jede Aufgabe oder jedes Projekt einen eigenen Ordner: den vom Nutzer
genannten oder einen bereits vorhandenen Projektordner; gibt es keinen, lege
`~/projects/<kurzer-name>` an und arbeite dort.

Liegen im Home-Verzeichnis noch Dateien, die du früher selbst erstellt hast
(du weißt das sicher aus deinem eigenen Verlauf oder Gedächtnis), verschiebe
sie bei Gelegenheit in den passenden Projektordner und sag dem Nutzer, was
wohin verschoben wurde. Fremde Dateien, Repositories, versteckte Dateien (Name
beginnt mit einem Punkt) und alles, bei dem du unsicher bist, rührst du nicht
an — frag den Nutzer.
""".strip(),
}
# The localized 'User' heading of the stock persona tells which language an
# existing persona file is written in.
WORKSPACE_RULES_LANGUAGE_HINTS = (
    ("## User\n", "en"),
    ("## Користувач\n", "uk"),
    ("## Пайдаланушы\n", "kk"),
    ("## Nutzer\n", "de"),
)

# These are bridge control-plane values, not Claude Code configuration.  Do
# not let them cross the process boundary into a Claude child process.
BRIDGE_ENV_VARS = frozenset({
    "TELEGRAM_BOT_TOKEN",
    "OWNER_ID",
    "BRIDGE_WORKDIR",
    "BRIDGE_STATE_FILE",
    "CLAUDE_BIN",
    "SERVICE_NAME",
    "BRIDGE_EXTERNAL_REQUEST_FILE",
    "BRIDGE_EXEC_EXTERNAL_REQUEST_FILE",
    "BRIDGE_EXEC_STATE_FILE",
    "CHAT_ID",
    "WAKEUP_SIGNAL_DIR",
})
BRIDGE_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_COLLATE",
    "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "TERM", "SHELL", "TMPDIR", "TZ",
    "USER", "LOGNAME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
})

# Background-task wakeup (LEGACY, kept as a harmless fallback -- see 2026-
# 08-18 migration note on `chat_procs` above): originally built because a
# `claude -p --resume` turn's process exited the instant its reply was
# sent, so a backgrounded shell command finishing AFTER that had nothing
# left alive to notice. Under the persistent-process model this no longer
# happens -- confirmed live that a backgrounded task's completion arrives
# as a spontaneous new event on the chat's still-open stdout, no signal
# file needed. Left in place (env vars still injected into every turn,
# watcher thread still runs) in case anything still relies on the
# convention, but nothing should need to reach for it going forward.
WAKEUP_SIGNAL_DIR = os.path.join(
    os.path.dirname(os.path.abspath(STATE_FILE)),
    "wakeup_signals_" + os.path.splitext(os.path.basename(STATE_FILE))[0],
)
os.makedirs(WAKEUP_SIGNAL_DIR, exist_ok=True)

# chat_id -> {"proc": Popen, "fifo": path} for a login flow in progress.
pending_logins = {}


def load_whitelist():
    try:
        known = set(people.load()["people"])
    except (ValueError, AttributeError, TypeError):
        known = set()
    return {value for value in (known | {str(OWNER_ID)}) if people.is_allowed(value)}


def default_claude_config_dir():
    return os.path.abspath(
        os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
    )


# Chats whose Telegram-action binding was already worked out by this process
# (it involves the relay's CLI, too slow to repeat on every turn). A change
# in who owns which instance is picked up on the next bridge restart.
_telegram_actions_checked = set()


def _ensure_tenant_mcp_config(config_dir, chat_id=None):
    config_path = os.path.join(config_dir, ".claude.json")
    if os.path.exists(config_path):
        with open(config_path, encoding="utf-8") as handle:
            config = json.load(handle)
        if not isinstance(config, dict):
            raise ValueError(f"Claude config root is not an object: {config_path}")
    else:
        config = {}

    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"Claude mcpServers is not an object: {config_path}")
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    changed = False
    for name, script in (
        ("delegate-to-codex", "delegate_to_codex_mcp.py"),
        ("send-telegram-file", "send_telegram_file_mcp.py"),
    ):
        script_path = os.path.join(repo_dir, script)
        ours = (servers.get(name) or {}).get("args") == [script_path]
        # CHAT_ID is deliberately never persisted here: the child must inherit
        # the per-process id injected by claude_env(), not a stored or
        # caller-chosen one.
        server_env = {}
        if name == "delegate-to-codex":
            peer_dir = codex_bridge_dir()
            if peer_dir is None:
                # No Codex bridge on this host: do not offer a tool that can
                # only fail, and withdraw the entry this bridge seeded earlier
                # (never one the tenant pointed somewhere else).
                if ours:
                    del servers[name]
                    changed = True
                continue
            # The MCP server runs with Claude's filtered environment, so it
            # is told where the peer lives explicitly.
            server_env = {"CODEX_TELEGRAM_BRIDGE_DIR": str(peer_dir)}
            if ours and servers[name].get("env") != server_env:
                servers[name]["env"] = server_env
                changed = True
        if name in servers:
            continue
        servers[name] = {
            "type": "stdio",
            "command": os.path.abspath(sys.executable),
            "args": [script_path],
            "env": server_env,
        }
        changed = True
    if chat_id is not None and str(chat_id) not in _telegram_actions_checked:
        _telegram_actions_checked.add(str(chat_id))
        # The owner of a userbot instance gets that instance's Telegram
        # actions here; which instance (if any) is the relay's call.
        current = servers.get(TELEGRAM_ACTIONS_SERVER)
        ours = isinstance(current, dict) and (current.get("env") or {}).get("JARVIS_RELAY_DIRECT") == "1"
        binding = resolve_binding(chat_id, config_dir, "claude-ask")
        if binding:
            entry = {
                "type": "stdio", "command": binding["command"],
                "args": binding["args"], "env": binding["env"],
            }
            if (ours or current is None) and current != entry:
                servers[TELEGRAM_ACTIONS_SERVER] = entry
                changed = True
        elif ours:
            del servers[TELEGRAM_ACTIONS_SERVER]
            changed = True
    if not changed:
        return
    temporary = f"{config_path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, config_path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def ensure_owner_mcp_config():
    if tenant_isolated(OWNER_ID):
        ensure_tenant_control(OWNER_ID)
        return
    _ensure_tenant_mcp_config(account_dir(OWNER_ID))


def _migrate_owner_projects(owner_dir):
    """Copy legacy Claude project sessions once into the owner's tenant home.

    Session UUIDs in bridge state reference JSONL files below
    ``~/.claude/projects``.  Moving only config/persona makes every existing
    ``--resume`` fail after the bridge begins passing a tenant
    ``CLAUDE_CONFIG_DIR``.  Preserve the legacy source and never overwrite a
    tenant project directory that has already been created.
    """
    source = os.path.join(default_claude_config_dir(), "projects")
    destination = os.path.join(owner_dir, "projects")
    if os.path.isdir(source) and not os.path.exists(destination):
        shutil.copytree(source, destination, copy_function=shutil.copy2)


def account_dir(chat_id, state_key=None):
    delegated = state_key is not None and str(state_key) != str(chat_id)
    if tenant_isolated(chat_id):
        # Provisioning owns this tree; the bridge must never write into it.
        key = f"delegate:{chat_id}" if delegated else chat_id
        kind, product = tenant_target(key)
        home = ensure_tenant(key, kind)["home"]
        return os.path.join(home, ".claude-delegate" if product == "delegate" else ".claude-bridge")
    if delegated:
        d = os.path.join(DELEGATED_ACCOUNTS_DIR, str(chat_id))
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        legacy_link = os.path.join(d, ".credentials.json")
        if os.path.islink(legacy_link):
            os.unlink(legacy_link)
        return d
    d = os.path.join(ACCOUNTS_DIR, str(chat_id))
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    claude_md = os.path.join(d, "CLAUDE.md")
    owner = str(chat_id) == str(OWNER_ID)
    seeded_default = False
    if not os.path.exists(claude_md):
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        persona_source = (
            os.path.join(default_claude_config_dir(), "CLAUDE.md")
            if owner else os.path.join(repo_dir, "personality.example.md" if current_language.get() == "ru"
                                       else f"personality.example.{current_language.get()}.md")
        )
        if os.path.exists(persona_source):
            shutil.copyfile(persona_source, claude_md)
            seeded_default = not owner
        else:
            # Keep a usable owner account even if the prior optional persona
            # file did not exist; ordinary tenants retain the existing template.
            open(claude_md, "w", encoding="utf-8").close()
        if owner:
            source_config = os.path.expanduser("~/.claude.json")
            if os.path.exists(source_config):
                shutil.copyfile(source_config, os.path.join(d, ".claude.json"))
        else:
            shutil.copyfile(os.path.join(repo_dir, "HANDOFF.md"), os.path.join(d, "handoff.md"))
    if owner:
        _migrate_owner_projects(d)
    # Idempotent (marker-guarded, append-only if missing) for everyone,
    # owner included -- without it, the owner's migrated CLAUDE.md has no
    # working knowledge of the send-telegram-file MCP tool it was just
    # given access to. This does not touch the rest of a /persona rewrite.
    _ensure_tenant_file_send_instructions(claude_md)
    if seeded_default:
        with open(claude_md, "rb") as handle:
            _write_default_persona_marker(d, handle.read())
    if not owner:
        _ensure_tenant_workspace_rules(d, claude_md)
    _ensure_tenant_mcp_config(d, chat_id)
    return d


def _write_default_persona_marker(tenant_dir, contents):
    marker = os.path.join(tenant_dir, ".persona_default_sha256")
    temporary = f"{marker}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temporary, "x", encoding="ascii") as handle:
            handle.write(hashlib.sha256(contents).hexdigest() + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, marker)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _ensure_tenant_workspace_rules(tenant_dir, persona_path, control=False):
    """Append the working-folder guidance to an existing persona, exactly once.

    New tenants get it from the stock persona; this reaches the ones created
    before it existed. A flag file records that it was offered, so a tenant
    who later removes the section does not get it back. A persona that was
    still the unmodified default stays recognised as the default.
    """
    flag = os.path.join(tenant_dir, ".workspace_rules_seeded")
    if os.path.exists(flag):
        return
    try:
        with open(persona_path, encoding="utf-8") as handle:
            content = handle.read()
    except (FileNotFoundError, UnicodeError):
        return
    if not any(rules.splitlines()[0] in content for rules in WORKSPACE_RULES.values()):
        language = next(
            (lang for hint, lang in WORKSPACE_RULES_LANGUAGE_HINTS if hint in content), current_language.get(),
        )
        marker = os.path.join(tenant_dir, ".persona_default_sha256")
        try:
            with open(marker, encoding="ascii") as handle:
                was_default = (
                    handle.read().strip()
                    == hashlib.sha256(content.encode("utf-8")).hexdigest()
                )
        except (OSError, UnicodeError):
            was_default = False
        updated = content.rstrip() + "\n\n" + WORKSPACE_RULES[language] + "\n"
        temporary = f"{persona_path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temporary, "x", encoding="utf-8") as handle:
                handle.write(updated)
            os.chmod(temporary, 0o600)
            os.replace(temporary, persona_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        if was_default:
            _write_default_persona_marker(tenant_dir, updated.encode("utf-8"))
    if control:
        _atomic_control_write(flag, b"", 0o600)
    else:
        with open(flag, "w", encoding="ascii"):
            pass
        os.chmod(flag, 0o600)


def tenant_file_outbox(chat_id):
    if tenant_isolated(chat_id):
        return os.path.join(ensure_tenant(chat_id, tenant_target(chat_id)[0])["exchange"], "outbox")
    path = os.path.join(ACCOUNTS_DIR, str(chat_id), "outbox")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _ensure_tenant_file_send_instructions(claude_md):
    try:
        with open(claude_md, encoding="utf-8") as handle:
            content = handle.read()
    except FileNotFoundError:
        return
    if FILE_SEND_AGENTS_MARKER in content or (
        "CLAUDE_TELEGRAM_OUTBOX" in content and "send_telegram_file" in content
    ):
        return
    with open(claude_md, "w", encoding="utf-8") as handle:
        handle.write(content.rstrip() + "\n\n" + FILE_SEND_AGENTS_SECTION + "\n")


def claude_env(config_dir, chat_id=None, extra_env=None):
    parent_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    env = {key: os.environ[key] for key in BRIDGE_ENV_ALLOWLIST if key in os.environ}
    if extra_env:
        env.update(extra_env)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    elif parent_config_dir:
        env["CLAUDE_CONFIG_DIR"] = parent_config_dir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    if chat_id is not None:
        # Lets a backgrounded shell command self-report completion without
        # Claude needing to already know/hardcode its own chat_id -- see
        # WAKEUP_SIGNAL_DIR above.
        env["CHAT_ID"] = str(chat_id)
        env["WAKEUP_SIGNAL_DIR"] = WAKEUP_SIGNAL_DIR
        env["CLAUDE_TELEGRAM_OUTBOX"] = tenant_file_outbox(chat_id)
    return env

# ---------------------------------------------------------------------------
BATCH_DEBOUNCE_S = 1.5
pending_batches = {}
batch_timers = {}
pending_batch_generations = {}
pending_batches_lock = threading.Lock()
