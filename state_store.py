import glob
import json
import os
import re
import secrets
import subprocess
import time

from strings import current_language, t

from runtime import (
    ACCOUNTS_DIR, CLAUDE_BIN, COST_WARNING_USD, OWNER_ID, PROJECTS_DIR, RESTART_SIGNAL_FILE,
    STATE_FILE, WORKDIR, claude_env, state_lock, tenant_isolated, tenant_target,
    tenant_tool_json,
)
from telegram_api import send_message


DELEGATE_KEY_PREFIX = "delegate:"


def _chat_state(state, chat_id):
    """Return a mutable per-chat entry without fixing its inherited language."""
    return state.setdefault(str(chat_id), {})


def default_language(state):
    owner_language = state.get(str(OWNER_ID), {}).get("language")
    return owner_language if owner_language in ("en", "ru", "uk", "kk", "de") else "en"


def get_language(state, chat_id):
    language = state.get(str(chat_id).removeprefix(DELEGATE_KEY_PREFIX), {}).get("language")
    return language if language in ("en", "ru", "uk", "kk", "de") else default_language(state)


def _set_chat_language(state, chat_id):
    current_language.set(get_language(state, chat_id))


def set_language(state, chat_id, language):
    with state_lock:
        _chat_state(state, chat_id)["language"] = language
        save_state(state)


def delegate_key(chat_id):
    """Return the stable bookkeeping key for a delegated process."""
    return f"{DELEGATE_KEY_PREFIX}{chat_id}"


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def get_session(state, chat_id):
    return state.get(str(chat_id), {}).get("session_id")


def set_session(state, chat_id, session_id, adopt_new=False):
    with state_lock:
        entry = _chat_state(state, chat_id)
        previous = entry.get("session_id")
        if session_id != previous:
            if (adopt_new and previous is None and entry.get("title_turn_count", 0)
                    and entry.get("title_turn_session_id") is None):
                # The first reply gives a new session its UUID after its first turn.
                entry["title_turn_session_id"] = session_id
            else:
                entry["title_turn_session_id"] = session_id
                entry["title_turn_count"] = 0
        entry["session_id"] = session_id
        entry["updated_at"] = time.time()
        save_state(state)


def get_pending_delegator(state, chat_id):
    return state.get(str(chat_id), {}).get("pending_delegator_session_id")


def set_pending_delegator(state, chat_id, session_id):
    with state_lock:
        entry = _chat_state(state, chat_id)
        entry["pending_delegator_session_id"] = session_id
        save_state(state)


def get_delegate_resume_selected(state, chat_id):
    return bool(state.get(str(delegate_key(chat_id)), {}).get("resume_selected"))


def set_delegate_resume_selected(state, chat_id, selected):
    with state_lock:
        entry = _chat_state(state, delegate_key(chat_id))
        entry["resume_selected"] = bool(selected)
        save_state(state)


def clear_session(state, chat_id):
    with state_lock:
        entry = state.get(str(chat_id))
        if entry:
            entry.pop("session_id", None)
            entry.pop("title_turn_session_id", None)
            entry.pop("title_turn_count", None)
            save_state(state)


def title_reminder_for_next_turn(state, chat_id):
    entry = state.get(str(chat_id), {})
    count = entry.get("title_turn_count", 0) if entry.get("title_turn_session_id") == entry.get("session_id") else 0
    next_turn = count + 1
    return next_turn == 2 or next_turn % 10 == 0


def record_title_turn(state, chat_id):
    """Count only a user turn successfully written to Claude."""
    with state_lock:
        entry = _chat_state(state, chat_id)
        session_id = entry.get("session_id")
        if entry.get("title_turn_session_id") != session_id:
            entry["title_turn_session_id"] = session_id
            entry["title_turn_count"] = 0
        entry["title_turn_count"] = entry.get("title_turn_count", 0) + 1
        save_state(state)


def _empty_usage():
    return {
        "calls": 0,
        "cost_usd": 0.0,
        "cost_baseline_usd": 0.0,  # see reset_cost_warning_baseline()
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "last_context_tokens": 0,
        "by_model": {},
    }


def add_usage(state, chat_id, session_id, result_event, notify_chat_id=None):
    if not session_id:
        return
    prev_cost = new_cost = baseline = None
    with state_lock:
        entry = _chat_state(state, chat_id)
        sessions = entry.setdefault("sessions", {})
        usage = sessions.setdefault(session_id, _empty_usage())
        usage.setdefault("by_model", {})
        usage.setdefault("cost_baseline_usd", 0.0)

        usage["calls"] += 1
        # total_cost_usd on a "result" event is the CUMULATIVE cost of the
        # whole resumed session/process, not a per-turn delta -- confirmed
        # empirically 2026-08-22 by watching it across several turns on one
        # persistent stream-json process (it only ever grows by the new
        # turn's own cost, never resets). Summing it turn over turn -- the
        # old behavior, correct back when bridge.py spawned a genuinely
        # fresh `claude -p` per message -- massively overcounts once a
        # session runs many turns under the 2026-08-19 persistent-process
        # model (roughly an N-term arithmetic-series overcount for an
        # N-turn session). Assign, don't accumulate.
        prev_cost = usage["cost_usd"]
        baseline = usage["cost_baseline_usd"]
        new_cost = result_event.get("total_cost_usd")
        if new_cost is not None:
            usage["cost_usd"] = new_cost
        u = result_event.get("usage") or {}
        usage["input_tokens"] += u.get("input_tokens") or 0
        usage["output_tokens"] += u.get("output_tokens") or 0
        usage["cache_read_tokens"] += u.get("cache_read_input_tokens") or 0
        usage["cache_creation_tokens"] += u.get("cache_creation_input_tokens") or 0
        usage["last_context_tokens"] = (
            (u.get("input_tokens") or 0)
            + (u.get("cache_read_input_tokens") or 0)
            + (u.get("cache_creation_input_tokens") or 0)
        )

        # Like total_cost_usd above, modelUsage[*].costUSD/inputTokens/
        # outputTokens are cumulative-for-the-session snapshots, not
        # per-turn deltas -- summing them via += across turns caused the
        # same N-term overcount (e.g. ~$200 shown for a model on a session
        # that actually cost ~$19 total). Assign the latest snapshot
        # instead of accumulating.
        model_usage = result_event.get("modelUsage")
        if model_usage:
            usage["by_model"] = {
                model_name: {
                    "cost_usd": mu.get("costUSD") or 0.0,
                    "input_tokens": mu.get("inputTokens") or 0,
                    "output_tokens": mu.get("outputTokens") or 0,
                }
                for model_name, mu in model_usage.items()
            }

        save_state(state)

    # cost_usd is cumulative for the session (see above), so comparing it
    # against a fixed baseline (0.0 until the first /compact, then reset
    # to whatever cost_usd was at that point -- see
    # reset_cost_warning_baseline()) fires exactly once per $100 accrued
    # since the last compaction, without a separate "already warned" flag.
    if new_cost is not None and prev_cost - baseline < COST_WARNING_USD <= new_cost - baseline:
        send_message(
            chat_id if notify_chat_id is None else notify_chat_id,
            t('state_store_add_usage_1', value0=COST_WARNING_USD, value1=new_cost),
        )


def reset_cost_warning_baseline(state, chat_id, session_id):
    """Called after a successful /compact so the $100 warning in
    add_usage() can fire again for cost accrued from this point forward --
    without this, cost_usd (cumulative for the whole session) stays above
    the threshold forever after the first warning, so a session that keeps
    compacting and growing again would never get warned a second time."""
    if not session_id:
        return
    with state_lock:
        entry = _chat_state(state, chat_id)
        sessions = entry.setdefault("sessions", {})
        usage = sessions.setdefault(session_id, _empty_usage())
        usage["cost_baseline_usd"] = usage.get("cost_usd", 0.0)
        save_state(state)


def get_usage(state, chat_id, session_id):
    if not session_id:
        return _empty_usage()
    return state.get(str(chat_id), {}).get("sessions", {}).get(session_id, _empty_usage())


def get_model(state, chat_id):
    return state.get(str(chat_id), {}).get("model")


def set_model(state, chat_id, model):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if model:
            entry["model"] = model
        else:
            entry.pop("model", None)
        save_state(state)


def get_effort(state, chat_id):
    """Return the optional Claude reasoning effort for this chat."""
    return state.get(str(chat_id), {}).get("effort")


def set_effort(state, chat_id, effort):
    """Persist an effort override; None leaves the CLI default in effect."""
    with state_lock:
        entry = _chat_state(state, chat_id)
        if effort:
            entry["effort"] = effort
        else:
            entry.pop("effort", None)
        save_state(state)


def get_voice_language(state, chat_id):
    """Language code pinned for voice transcription (Whisper). Separate from
    the UI locale in get_language. "auto" lets the model detect the language."""
    return state.get(str(chat_id), {}).get("voice_language", "uk")


def set_voice_language(state, chat_id, language):
    with state_lock:
        _chat_state(state, chat_id)["voice_language"] = language
        save_state(state)


def get_permission_mode(state, chat_id):
    """None means bypass (current default behavior, unchanged)."""
    return state.get(str(chat_id), {}).get("permission_mode")


def set_permission_mode(state, chat_id, mode):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if mode and mode != "bypass":
            entry["permission_mode"] = mode
        else:
            entry.pop("permission_mode", None)
        save_state(state)


def get_workspace(state, chat_id):
    if tenant_isolated(chat_id):
        stored = state.get(str(chat_id), {}).get("workspace")
        if (isinstance(stored, str) and not os.path.isabs(stored)
                and ".." not in stored.split("/")
                and (stored == "workspace" or stored.startswith("workspace/"))):
            return stored
        return "workspace"
    return state.get(str(chat_id), {}).get("workspace") or WORKDIR


def set_workspace(state, chat_id, path):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if path:
            entry["workspace"] = path
        else:
            entry.pop("workspace", None)
        save_state(state)


def set_pending_prompt(state, chat_id, prompt, session_id=None, message_text=None):
    """Remember a denied prompt for /approve, bound to the session it ran in."""
    with state_lock:
        entry = _chat_state(state, chat_id)
        entry["pending_prompt"] = prompt
        entry["pending_prompt_session_id"] = session_id
        entry["pending_prompt_id"] = secrets.token_hex(4)
        entry["pending_prompt_message_text"] = message_text
        save_state(state)
        return entry["pending_prompt_id"]


def get_pending_prompt(state, chat_id):
    return state.get(str(chat_id), {}).get("pending_prompt")


def pending_prompt_is_current(state, chat_id):
    """False when the pending approval belongs to a session that is no longer
    active (e.g. a late result from a process replaced by /new or /resume)."""
    entry = state.get(str(chat_id), {})
    if "pending_prompt_session_id" not in entry:
        return True  # entries written before session binding existed
    bound = entry.get("pending_prompt_session_id")
    return not bound or bound == entry.get("session_id")


def clear_pending_prompt(state, chat_id):
    with state_lock:
        entry = state.get(str(chat_id))
        if entry:
            entry.pop("pending_prompt", None)
            entry.pop("pending_prompt_session_id", None)
            entry.pop("pending_prompt_id", None)
            entry.pop("pending_prompt_message_text", None)
            save_state(state)


def set_delegate_request_id(state, chat_id, request_id):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if request_id:
            entry["delegate_request_id"] = request_id
        else:
            entry.pop("delegate_request_id", None)
        save_state(state)


def pop_delegate_request_id(state, chat_id):
    with state_lock:
        entry = state.get(str(chat_id)) or {}
        request_id = entry.pop("delegate_request_id", None)
        if request_id:
            save_state(state)
        return request_id


def set_pending_delivery(state, chat_id, delivery):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if delivery:
            entry["pending_delivery"] = delivery
        else:
            entry.pop("pending_delivery", None)
        save_state(state)


def enqueue_pending_delivery(state, chat_id, delivery):
    """Persist a new final; return whether it became the active head."""
    with state_lock:
        entry = _chat_state(state, chat_id)
        if isinstance(entry.get("pending_delivery"), dict):
            entry.setdefault("pending_delivery_queue", []).append(delivery)
            head = False
        else:
            entry["pending_delivery"] = delivery
            head = True
        save_state(state)
        return head


def advance_pending_delivery(state, chat_id):
    """Acknowledge or discard the head and promote the next final, if any."""
    with state_lock:
        entry = _chat_state(state, chat_id)
        queue = entry.get("pending_delivery_queue") or []
        if queue:
            next_delivery = queue.pop(0)
            next_delivery["next_retry_at"] = 0
            entry["pending_delivery"] = next_delivery
            if not queue:
                entry.pop("pending_delivery_queue", None)
        else:
            entry.pop("pending_delivery", None)
            entry.pop("pending_delivery_queue", None)
            next_delivery = None
        save_state(state)
        return next_delivery


def pending_delivery_head(state, chat_id):
    with state_lock:
        delivery = (state.get(str(chat_id)) or {}).get("pending_delivery")
        return dict(delivery) if isinstance(delivery, dict) else None


def pending_deliveries(state):
    """Snapshot of (state_key, delivery) for every final not yet acknowledged."""
    with state_lock:
        return [
            (key, dict(entry["pending_delivery"]))
            for key, entry in state.items()
            if isinstance(entry, dict) and isinstance(entry.get("pending_delivery"), dict)
        ]


# Checking an isolated tenant's login costs a sudo + tenant-run + claude round trip (~0.5 s) and the status
# is consulted for every incoming message, so a positive answer is remembered briefly.
ISOLATED_READY_TTL_S = 30
_isolated_ready_at = {}


def forget_isolated_ready(chat_id):
    _isolated_ready_at.pop(str(chat_id), None)


def get_account_status(state, chat_id):
    """None (not started) / ``awaiting_code`` / ``ready``.

    The owner has no stored status on installs that predate per-chat accounts,
    so they count as ready once their own account home holds credentials. On a
    fresh install it does not yet (credentials are never copied from
    ``~/.claude``), and the owner is walked through ``/login`` like any other
    chat instead of getting a raw CLI "not logged in" error. Once ``/login``
    starts, its persisted temporary status wins so the next Telegram message
    can be consumed as the OAuth code. A delegated key has no such default.
    """
    status = state.get(str(chat_id), {}).get("account_status")
    if status and (not tenant_isolated(chat_id) or status != "ready"):
        return status
    if tenant_isolated(chat_id):
        key, now = str(chat_id), time.time()
        if now - _isolated_ready_at.get(key, 0) < ISOLATED_READY_TTL_S:
            return "ready"
        kind, _ = tenant_target(chat_id)
        result = tenant_tool_json(chat_id, kind, "claude", ("auth", "status"))
        if result.get("loggedIn"):
            _isolated_ready_at[key] = now
            return "ready"
        _isolated_ready_at.pop(key, None)
        return None
    if str(chat_id) == str(OWNER_ID) and os.path.exists(
        os.path.join(ACCOUNTS_DIR, str(OWNER_ID), ".credentials.json")
    ):
        return "ready"
    return None


def set_account_status(state, chat_id, status):
    with state_lock:
        entry = _chat_state(state, chat_id)
        if status:
            entry["account_status"] = status
        else:
            entry.pop("account_status", None)
        save_state(state)


def set_pending_restart(state, chat_id, message_id):
    # Not per-chat -- this whole bridge instance is restarting, tracked
    # once at the top level so the fresh process (after systemctl restart
    # kills this one) knows which message to edit to "done" on startup.
    with state_lock:
        state["_pending_restart"] = {"chat_id": chat_id, "message_id": message_id}
        save_state(state)


def pop_pending_restart(state):
    with state_lock:
        info = state.pop("_pending_restart", None)
        if info:
            save_state(state)
        return info


def request_restart(chat_id):
    # A dedicated file, not a key in `state` -- the running process holds
    # `state` purely in memory after its own startup load, so an external
    # write to state.json (e.g. from a one-off script simulating this call)
    # would never be seen until the process itself happened to reload it,
    # which it never does. This file is freshly checked from disk every
    # loop iteration instead, so an external trigger actually works.
    with open(RESTART_SIGNAL_FILE, "w") as f:
        json.dump({"chat_id": chat_id}, f)


def pop_restart_request():
    if not os.path.exists(RESTART_SIGNAL_FILE):
        return None
    try:
        with open(RESTART_SIGNAL_FILE) as f:
            info = json.load(f)
    except Exception:
        info = None
    try:
        os.remove(RESTART_SIGNAL_FILE)
    except FileNotFoundError:
        pass
    return info


_LIMIT_MONTHS = {month: index for index, month in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1
)}


def _localize_limit_line(line):
    match = re.fullmatch(
        r"(Current session|Current week)(?: \((.+?)\))?:\s*(\d+)% used\s*[·•]\s*resets\s+(.+)",
        line,
    )
    if not match:
        return line
    base, qualifier = match.group(1), match.group(2)
    if base == "Current session":
        label = t("account_limit_session")
    elif qualifier is None or qualifier == "all models":
        label = t("account_limit_week")
    else:
        label = t("account_limit_week_model", value0=qualifier)
    reset = match.group(4)
    date = re.fullmatch(r"([A-Za-z]{3})\s+(\d{1,2}),\s+(\d{1,2})(am|pm)(.*)", reset)
    if date and date.group(1) in _LIMIT_MONTHS:
        hour = int(date.group(3)) % 12 + (12 if date.group(4) == "pm" else 0)
        reset = f"{int(date.group(2)):02d}.{_LIMIT_MONTHS[date.group(1)]:02d} {hour:02d}:00{date.group(5)}"
    return t("account_limit_line", label=label, percent=match.group(3), reset=reset)


def fetch_account_limits(config_dir=None, chat_id=None):
    """Shell out to Claude Code's own /usage slash command for real account-level
    5-hour/weekly rate limit info. Runs as a standalone call (no --resume) so it
    doesn't pollute any conversation's session transcript -- and with
    --no-session-persistence so it doesn't create a throwaway session file of
    its own either (found live 2026-08-18: every /usage call was leaving a
    permanent 6-line junk session behind, 58 of them had piled up in
    ~/.claude/projects/-home-mishin/ alone before this was caught).

    Returns just the two headline lines (session / week), not the verbose
    "what's contributing" breakdown.
    """
    if chat_id is not None and tenant_isolated(chat_id):
        kind, _ = tenant_target(chat_id)
        result = tenant_tool_json(chat_id, kind, "account-limits")
        headline = result.get("lines", [])
        return "\n".join(_localize_limit_line(line) for line in headline) if headline else t('state_store_fetch_account_limits_2')
    try:
        proc = subprocess.run(
            [
                CLAUDE_BIN,
                "-p",
                "/usage",
                "--output-format=stream-json",
                "--verbose",
                "--dangerously-skip-permissions",
                "--no-session-persistence",
            ],
            cwd=WORKDIR,
            env=claude_env(config_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") == "result":
                text = d.get("result", "")
                headline = [
                    ln.strip()
                    for ln in text.splitlines()
                    if ln.strip().startswith(("Current session", "Current week"))
                ]
                return "\n".join(_localize_limit_line(ln) for ln in headline) if headline else text
    except Exception as e:
        return t('state_store_fetch_account_limits_1', value0=e)
    return t('state_store_fetch_account_limits_2')


def projects_dir_for(config_dir, workspace):
    root = os.path.expanduser(config_dir) if config_dir else os.path.expanduser("~/.claude")
    return os.path.join(root, "projects", (workspace or WORKDIR).replace("/", "-"))


def session_message_count(session_id, projects_dir=PROJECTS_DIR):
    if not session_id:
        return None
    path = os.path.join(projects_dir, f"{session_id}.jsonl")
    if not os.path.exists(path):
        return None
    count = 0
    try:
        with open(path) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") in ("user", "assistant"):
                    count += 1
    except Exception:
        pass
    return count


def _clip(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def _user_text(event):
    """Text a person typed in a user event; tool results, system wrappers and notifications are skipped."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = " ".join(block.get("text", "") for block in content
                           if isinstance(block, dict) and block.get("type") == "text"
                           and not str(block.get("text", "")).startswith("<bridge-note>"))
    if not isinstance(content, str) or event.get("isMeta") or event.get("isSidechain"):
        return ""
    content = content.strip()
    return "" if not content or content.startswith("<") else content


def session_digest(lines):
    """One-line description of a session: Claude's own title when it wrote one, else the first real question;
    followed by the last thing the person asked. Returns (preview, messages)."""
    title = ai_title = first = fallback = last = ""
    messages = 0
    for line in lines:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        kind = event.get("type")
        if kind in ("user", "assistant"):
            messages += 1
        if kind == "custom-title" and event.get("customTitle"):
            title = event["customTitle"]
        elif kind == "ai-title" and event.get("aiTitle"):
            ai_title = event["aiTitle"]
        elif kind == "last-prompt" and isinstance(event.get("lastPrompt"), str):
            last = event["lastPrompt"].split("<bridge-note>")[0]
        elif kind == "user":
            text = _user_text(event)
            if text and not first and len(text) >= 12:
                first = text
            if text and not fallback:
                fallback = text
        if not fallback and isinstance(event.get("content"), str) and event["content"].strip():
            fallback = event["content"].strip()
    head = title or ai_title or first or fallback
    preview = _clip(head, 50)
    if last and _clip(last, 30) != _clip(head, 30) and head:
        preview += " \u21b3 " + _clip(last, 35)
    return preview, messages


def list_sessions(projects_dir=PROJECTS_DIR, limit=10):
    files = glob.glob(os.path.join(projects_dir, "*.jsonl"))
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    out = []
    for path in files[:limit]:
        sid = os.path.basename(path)[:-6]
        mtime = time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(path)))
        preview = ""
        try:
            with open(path, encoding="utf-8") as f:
                preview, _ = session_digest(f)
        except (OSError, UnicodeError):
            pass
        out.append((sid, mtime, preview))
    return out
