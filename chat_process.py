import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid

from strings import current_language, t

from runtime import (
    CHAT_PROC_IDLE_TIMEOUT_S, CLAUDE_BIN, EDIT_THROTTLE_S, EXTERNAL_RESULT_DIR, STATE_FILE,
    STATE_INSTANCE_NAME, THINKING_SPINNER_FRAMES, WORKDIR, busy_chats, chat_procs,
    chat_procs_lock, claude_env, attachment_statuses, intake_lock, intake_queues,
    pending_batches, pending_batches_lock, pending_progress_lock,
    pending_progress_msg_ids,
    tenant_target, tenant_isolated, tenant_run_argv, tenant_file_outbox,
    session_title_prompt_path, SESSION_TITLE_NOTE, MID_TURN_NOTE, latest_user_message_id,
)
from state_store import (
    _set_chat_language, add_usage, clear_pending_prompt, delegate_key,
    get_pending_delegator, get_session,
    pending_deliveries, pending_delivery_head, enqueue_pending_delivery,
    advance_pending_delivery, pop_delegate_request_id, reset_cost_warning_baseline,
    record_title_turn, set_pending_delegator, title_reminder_for_next_turn,
    set_pending_delivery, set_pending_prompt, set_session,
)
from telegram_api import (
    edit_rich, extract_existing_files, send_attachment, send_message, send_rich,
    split_rich_text, tg_call,
)
from telegram_format import escape_mdv2, fenced_code, mdv2_fenced_code, strip_mdv2

# The CLI's own sign-in failures tell the reader to run `claude auth login`
# (or /login) in a terminal. In Telegram the way back is the bridge's /login.
_AUTH_FAILURE_RE = re.compile(
    r"failed to authenticate|authentication_error|oauth token (?:has )?expired"
    r"|not logged in|please run /login|claude auth login|claude setup-token",
    re.IGNORECASE,
)


def is_auth_failure(event):
    """True for a turn's "result" event that only reports a sign-in failure."""
    text = str(event.get("result") or "").strip()
    if not text or len(text) > 1000:
        return False
    if not (event.get("is_error") or text.lower().startswith("failed to authenticate")):
        return False
    return bool(_AUTH_FAILURE_RE.search(text))


def tool_call_line(name, tool_input):
    if name == "Bash":
        cmd = tool_input.get("command", "")[:500]
        return f"🔧 Bash:\n{fenced_code(cmd)}"
    if name in ("Read",):
        return f"📖 Read: `{tool_input.get('file_path', '')}`"
    if name in ("Write", "Edit"):
        return f"✏️ {name}: `{tool_input.get('file_path', '')}`"
    if name in ("WebSearch",):
        return f"🔍 WebSearch: `{tool_input.get('query', '')[:150]}`"
    if name in ("WebFetch",):
        return f"🌐 WebFetch: `{tool_input.get('url', '')}`"
    keys_preview = json.dumps(tool_input, ensure_ascii=False)[:300]
    return f"🔧 {name}:\n{fenced_code(keys_preview)}"


def draft_tool_label_and_content(name, tool_input):
    """Same tool dispatch as tool_call_line, but returns (label, content)
    separately instead of one pre-formatted string -- for the live draft,
    where the label sits on its own line above the code block, not baked
    into it."""
    if name == "Bash":
        return "🔧 Bash", tool_input.get("command", "")
    if name == "Read":
        return "📖 Read", tool_input.get("file_path", "")
    if name in ("Write", "Edit"):
        return f"✏️ {name}", tool_input.get("file_path", "")
    if name == "WebSearch":
        return "🔍 WebSearch", tool_input.get("query", "")
    if name == "WebFetch":
        return "🌐 WebFetch", tool_input.get("url", "")
    return f"🔧 {name}", json.dumps(tool_input, ensure_ascii=False)


def _draft_clean(s, limit=200):
    s = strip_mdv2(s)
    s = s.replace("```", "").replace("`", "").replace("\\", "")
    return re.sub(r"\s+", " ", s).strip()[:limit]


def write_last_turn(chat_id, text, delegated=False, ok=True):
    """Signal a completed turn's final text via a plain file instead of
    Telegram's getUpdates -- this process already owns that bot token's
    getUpdates stream exclusively (only one consumer can ever see a given
    update), so an external script polling the same API would just starve.
    bridge_exec.py polls this file instead."""
    path = os.path.join(
        os.path.dirname(os.path.abspath(STATE_FILE)),
        f"last_turn_{STATE_INSTANCE_NAME}{'_delegate' if delegated else ''}_{chat_id}.json",
    )
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"text": text, "ts": time.time(), "ok": bool(ok)}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


DELIVERY_MAX_ATTEMPTS = 8
DELIVERY_FIRST_RETRY_S = 30
_delivery_guard = threading.Lock()
_delivering_keys = set()


def _finish_delivery(state, state_key, delivery, ok):
    advance_pending_delivery(state, state_key)
    text = delivery.get("text") or ""
    if not ok:
        text = t('chat_process_finish_delivery_1') + text
    if delivery.get("signal_last_turn"):
        write_last_turn(
            delivery.get("chat_id"), text, delegated=bool(delivery.get("delegated")), ok=ok,
        )
    write_request_result(
        delivery.get("request_id"), text, ok=not delivery.get("stopped"), delivered=ok,
    )


def deliver_pending_final(state, state_key, delivery):
    """Deliver a persisted final answer from its first unacknowledged chunk.

    Only one delivery per state key runs at a time, so the retry loop can
    never duplicate an attempt the finishing turn is still making. Returns
    True once every chunk has been acknowledged by Telegram."""
    if delivery.get("chat_id") is not None:
        _set_chat_language(state, delivery["chat_id"])
    with _delivery_guard:
        if state_key in _delivering_keys:
            return False
        _delivering_keys.add(state_key)
    try:
        if pending_delivery_head(state, state_key) != delivery:
            return False
        chat_id, text = delivery.get("chat_id"), delivery.get("text")
        if chat_id is None or not isinstance(text, str):
            advance_pending_delivery(state, state_key)
            return False
        parts = delivery.get("parts")
        if not isinstance(parts, list) or not parts:
            parts = split_rich_text(text)
        for index in range(int(delivery.get("next_part") or 0), len(parts)):
            if index == 0 and delivery.get("edit_message_id") is not None:
                result = edit_rich(chat_id, delivery["edit_message_id"], parts[0])
            else:
                result = send_rich(chat_id, parts[index])
            if not result or not result.get("ok"):
                attempts = int(delivery.get("attempts") or 0) + 1
                if attempts == 1:
                    # Don't keep a waiting bridge_exec.py caller blocked on
                    # Telegram retries: it gets the text now, flagged as not
                    # yet delivered; a later successful retry re-signals ok.
                    pending_text = t('chat_process_deliver_pending_final_1') + text
                    if delivery.get("signal_last_turn"):
                        write_last_turn(
                            chat_id, pending_text,
                            delegated=bool(delivery.get("delegated")), ok=False,
                        )
                    write_request_result(
                        delivery.get("request_id"), pending_text,
                        ok=not delivery.get("stopped"), delivered=False,
                    )
                    delivery = dict(delivery, request_id=None)
                if attempts >= DELIVERY_MAX_ATTEMPTS:
                    print(f"giving up final delivery for {state_key} after {attempts} attempts", flush=True)
                    _finish_delivery(state, state_key, delivery, ok=False)
                    return False
                set_pending_delivery(state, state_key, dict(
                    delivery, parts=parts, next_part=index, attempts=attempts,
                    # A failed in-place edit is retried as a fresh message.
                    edit_message_id=None,
                    next_retry_at=time.time() + min(300, 2 ** attempts),
                ))
                return False
            delivery = dict(delivery, parts=parts, next_part=index + 1)
            if index + 1 < len(parts):
                set_pending_delivery(state, state_key, delivery)
        _finish_delivery(state, state_key, delivery, ok=True)
        return True
    finally:
        with _delivery_guard:
            _delivering_keys.discard(state_key)


def retry_pending_finals(state):
    now = time.time()
    for state_key, delivery in pending_deliveries(state):
        if float(delivery.get("next_retry_at") or 0) <= now:
            deliver_pending_final(state, state_key, delivery)


def _pending_delivery_watcher_loop(state):
    while True:
        try:
            retry_pending_finals(state)
        except Exception:
            print(traceback.format_exc()[-1500:], flush=True)
        time.sleep(2)


REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


def write_request_result(request_id, text, ok=True, delivered=True):
    """Result for exactly one bridge_exec.py request (see EXTERNAL_REQUEST_DIR)."""
    if not request_id or not REQUEST_ID_RE.fullmatch(str(request_id)):
        return
    try:
        os.makedirs(EXTERNAL_RESULT_DIR, mode=0o700, exist_ok=True)
        target = os.path.join(EXTERNAL_RESULT_DIR, f"{request_id}.json")
        temporary = os.path.join(EXTERNAL_RESULT_DIR, f".{request_id}.{os.getpid()}.tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"text": text, "ok": bool(ok), "delivered": bool(delivered),
                       "ts": time.time()}, handle, ensure_ascii=False)
        os.replace(temporary, target)
    except OSError as exc:
        print(f"could not write request result {request_id}: {exc}", flush=True)


def _format_turn_footer(state, chat_id, ts, preserve_current_session=False):
    """Токены on every turn; a delegation-only note on a turn that
    actually came through bridge_exec.py (not a per-message thing, per
    the owner directly), symmetric to codex-telegram-bot's identical fix
    in bot.py's run_turn finalize. prior_session_id is the OWNER's own
    session from before this delegated call touched anything (empty
    string "" if there wasn't one) -- so they can return to their own
    conversation, separate from `session_id` below, which is whatever
    this delegated task itself ended up using."""
    parts = []
    session_id = ts.get("current_session_id")
    prior_session_id = get_pending_delegator(state, chat_id)
    usage = ts.get("last_usage")
    if usage:
        token_parts = []
        for key, label in (("input_tokens", "in"), ("cache_read_input_tokens", "cached"),
                            ("output_tokens", "out")):
            if key in usage:
                token_parts.append(f"{label}: {usage[key]}")
        if token_parts:
            line = t('chat_process_format_turn_footer_1', value0=', '.join(token_parts))
            if session_id and prior_session_id is None:
                line += " · " + t('chat_process_format_turn_footer_session', value0=session_id[:8])
            parts.append(line)
    if prior_session_id is not None and session_id:
        if prior_session_id:
            parts.append(
                t('chat_process_format_turn_footer_2', value0=prior_session_id[:8], value1=session_id[:8])
            )
        else:
            parts.append(t('chat_process_format_turn_footer_3', value0=session_id[:8]))
        set_pending_delegator(state, chat_id, None)
        # For ordinary owner turns, restore the owner's own pre-delegation
        # session right away (the existing fix mirrored in
        # codex-telegram-bot's bot.py run_turn finalize), so the next message
        # cannot accidentally continue a delegated session. A delegate has a
        # separate state entry, so preserve_current_session keeps that entry
        # on its own session while the owner entry remains untouched.
        set_session(
            state,
            chat_id,
            ts["current_session_id"] if preserve_current_session else prior_session_id or None,
        )
    return "\n\n".join(parts)


def _new_turn_accumulator(state, chat_id):
    """Fresh per-turn accumulator for _chat_reader_loop. One of these is
    live at a time per chat process; reset right after each delivered
    "result" event so state from one turn never bleeds into the next."""
    return {
        "log_lines": [],
        "current_session_id": get_session(state, chat_id),
        "last_draft_edit": 0.0,
        "final_text": None,
        "last_usage": None,
        "last_text_log_index": None,
        "last_text_log_raw": None,
        "denials": [],
        "auth_failed": False,
        "written_files": [],
        "compact_outcome": None,
        "compact_done_event": None,
        "delivered": False,
        # Draft rendering state, two levels:
        # - draft_thought: the current "thinking"/text block, plain (no
        #   code formatting). Stays as an anchor across however many tool
        #   calls happen under it.
        # - draft_cmd / draft_res: the current tool call + its result,
        #   each their own code block, overwriting the previous pair the
        #   same way as before -- but scoped UNDER the current thought.
        "draft_thought": None,
        "draft_cmd_label": None,
        "draft_cmd": None,
        "draft_res_blocks": [],  # list of (label, content)
        # message_id of the live progress message this turn (see
        # _flush_draft) -- None until the first flush sends it.
        "progress_msg_id": None,
        "progress_attempted": False,
        # Braille-spinner frame index (see THINKING_SPINNER_FRAMES) --
        # advances on every actual send/edit, purely cosmetic "still alive"
        # signal now that we no longer get Telegram's own native draft
        # animation for free.
        "spinner_i": 0,
        "progress_lock": threading.Lock(),
        "latency": None,
    }


def _flush_draft(chat_id, ts, force=False):
    # Show a static 🤔 prefix, but keep the useful tool/result snapshot.  The
    # old spinner edited the message continuously; updates now happen only
    # when real stream data arrives and are globally throttled per turn.
    lines = []
    if ts["draft_thought"]:
        lines.append(escape_mdv2(ts["draft_thought"]))
    if ts["draft_cmd"]:
        lines.append(escape_mdv2(f"{ts['draft_cmd_label']}:"))
        lines.append(mdv2_fenced_code(ts['draft_cmd']))
        for label, content in ts["draft_res_blocks"]:
            lines.append(escape_mdv2(f"{label}:"))
            lines.append(mdv2_fenced_code(content))
    body = "\n".join(lines) if lines else t('chat_process_flush_draft_1')
    text = f"🤔 {body}"

    with ts["progress_lock"]:
        if ts["delivered"]:
            return
        now = time.time()
        if (
            ts["progress_msg_id"] is not None
            and now - ts["last_draft_edit"] < EDIT_THROTTLE_S
        ):
            return
        if ts["progress_msg_id"] is None:
            if ts["progress_attempted"]:
                return
            ts["progress_attempted"] = True
            r = tg_call(
                "sendMessage",
                {"chat_id": chat_id, "text": text, "parse_mode": "MarkdownV2"},
            )
            if not r.get("ok") and r.get("error_code") != 429:
                r = tg_call("sendMessage", {"chat_id": chat_id, "text": text})
            if r.get("ok"):
                ts["progress_msg_id"] = r["result"]["message_id"]
                timing = ts.get("latency")
                if timing and timing.get("card") is None:
                    timing["card"] = time.monotonic()
        else:
            params = {
                "chat_id": chat_id, "message_id": ts["progress_msg_id"],
                "text": text, "parse_mode": "MarkdownV2",
            }
            r = tg_call("editMessageText", params)
            if not r.get("ok"):
                desc = str(r.get("description", "")).lower()
                if "not modified" not in desc and r.get("error_code") != 429:
                    params["text"] = strip_mdv2(text).replace("```", "")
                    params.pop("parse_mode", None)
                    r = tg_call("editMessageText", params)
            if r.get("ok") or "not modified" in str(r.get("description", "")).lower():
                timing = ts.get("latency")
                if timing and timing.get("card") is None:
                    timing["card"] = time.monotonic()
        ts["last_draft_edit"] = now


def _compact_draft_watchdog(chat_id, ts, language="en"):
    """Refreshes the "🗜 Сжимаю контекст..." progress message every 15s
    with an updated elapsed-time counter for as long as a real compaction
    is running (a real persisted message -- see _flush_draft -- doesn't
    expire on its own the way the old sendMessageDraft did, so this is now
    a live counter rather than something keeping the message from vanishing).
    Exits as soon as ts["compact_done_event"] is set (compact_result
    arrived) or, as a belt-and-suspenders cap, after 20 minutes."""
    current_language.set(language)
    start = time.time()
    done = ts["compact_done_event"]
    while not done.wait(timeout=15):
        elapsed = int(time.time() - start)
        ts["draft_thought"] = t('chat_process_compact_draft_watchdog_1', value0=elapsed)
        _flush_draft(chat_id, ts, force=True)
        if elapsed > 1200:
            return


def _blocked_message(denials):
    """Build one bounded MarkdownV2 message containing readable denied inputs."""
    lines = [escape_mdv2(t('chat_process_deliver_turn_result_6').replace('**', ''))]
    def wire_length(value):
        return len(value.encode("utf-16-le")) // 2
    for denial in denials[:10]:
        name = str(denial.get("tool_name") or "?")[:80]
        tool_input = denial.get("tool_input") or {}
        if name == "Bash" and isinstance(tool_input, dict):
            content = str(tool_input.get("command") or "")
            limit = 1200
        else:
            content = json.dumps(tool_input, ensure_ascii=False, indent=2)
            limit = 600
        original_length = len(content)
        preview = content[:limit]
        truncated = original_length > limit
        # Keep room for the escaped code and the closing fence. A long list
        # of denials must still fit Telegram's 4096-character text limit.
        remaining = 4000 - wire_length("\n\n".join(lines)) - wire_length(escape_mdv2(name)) - 16
        if remaining < 80:
            break
        while preview:
            displayed = preview + ("\n" + t('permission_truncated', value0=original_length) if truncated else "")
            if wire_length(mdv2_fenced_code(displayed)) <= remaining:
                break
            preview = preview[:-40]
            truncated = True
        if not preview:
            break
        lines.append(escape_mdv2(name) + "\n" + mdv2_fenced_code(displayed))
    return "\n\n".join(lines)


def _log_turn_latency(chat_id, ts):
    timing = ts.get("latency")
    if not timing or timing.get("logged"):
        return
    timing["logged"] = True
    write = timing["write"]
    def milliseconds(value):
        return str(round((value - write) * 1000)) if value is not None else "-"
    recv = timing.get("recv")
    recv_to_write = str(round((write - recv) * 1000)) if recv is not None else "-"
    print(
        f"turn-latency chat={chat_id} recv_to_write={recv_to_write} "
        f"write_to_first_event={milliseconds(timing.get('event'))} "
        f"write_to_first_delta={milliseconds(timing.get('delta'))} "
        f"write_to_card={milliseconds(timing.get('card'))} "
        f"process_age={timing['process_age']:.3f}", flush=True,
    )


def _deliver_turn_result(
    chat_id, state, ts, prompt, proc, stopped=False, output_chat_id=None, delegated=False,
):
    """Everything that used to happen after run_claude() returned, plus
    dispatch_turn()'s own tail (attachments, denial handling) -- merged
    here because in the persistent-process model EVERY turn, whether we
    explicitly wrote it to stdin or it's a spontaneous reply to a
    background task finishing on its own, is delivered from
    _chat_reader_loop, not from whoever originally called dispatch_turn."""
    telegram_chat_id = chat_id if output_chat_id is None else output_chat_id
    _log_turn_latency(chat_id, ts)
    _set_chat_language(state, telegram_chat_id)
    # Late draft refreshes (compaction watchdog, stream deltas) must not
    # overwrite the progress message once it becomes the final answer.
    with ts["progress_lock"]:
        ts["delivered"] = True
    if ts["compact_done_event"]:
        ts["compact_done_event"].set()
    log_lines = ts["log_lines"]
    final_text = ts["final_text"]

    # The last assistant text block is what becomes the final answer
    # (echoed in the "result" event) -- drop it from the process log so
    # it isn't duplicated between the collapsible process block and the
    # answer.
    if (
        ts["last_text_log_index"] is not None
        and final_text is not None
        and ts["last_text_log_raw"] is not None
        and ts["last_text_log_raw"].strip() == final_text.strip()
        and 0 <= ts["last_text_log_index"] < len(log_lines)
    ):
        del log_lines[ts["last_text_log_index"]]

    process_rich_text = None
    if log_lines:
        # Leaves room for the <details> wrapper under RICH_MAX_CHARS, so the
        # process block never gets split across messages.
        MAIN_BUDGET = 29500
        LAST_TOOL_RESERVE = 2000
        budget = MAIN_BUDGET + LAST_TOOL_RESERVE
        visible = []
        used = 0
        for line in reversed(log_lines):
            cost = len(line) + 1
            if used + cost > budget and visible:
                break
            visible.append(line)
            used += cost
        visible.reverse()
        hidden = len(log_lines) - len(visible)
        body_lines = [t('chat_process_deliver_turn_result_1', value0=hidden)] if hidden > 0 else []
        body_lines.extend(visible)
        body = "\n".join(body_lines)
        process_rich_text = (
            t('chat_process_deliver_turn_result_2', value0=len(log_lines), value1=body)
        )

    with chat_procs_lock:
        is_current_proc = chat_procs.get(chat_id, {}).get("proc") is proc
    if ts["current_session_id"]:
        # A /new or /resume may already have detached this process while
        # its reader was draining the old stdout. That stale result must
        # not restore the session the command just replaced.
        if is_current_proc:
            set_session(state, chat_id, ts["current_session_id"], adopt_new=True)

    if stopped:
        # This path fires whenever the persistent process ends with a turn
        # still pending -- an explicit /stop, but also /new, /resume, a
        # /model|/mode|/workspace change, a /restart, or a genuine crash of
        # the underlying `claude` process (confirmed live 2026-08-24: a
        # long-running /compact on a large session can end this way with
        # no exception or stderr output anywhere). "по /stop" would lie in
        # every case except the first, so keep the wording cause-agnostic.
        text_out = t('chat_process_deliver_turn_result_3')
    elif ts.get("auth_failed"):
        # Not the CLI's terminal advice: the owner signs in from Telegram.
        text_out = t('chat_process_login_expired', value0="/login delegate" if delegated else "/login")
    elif final_text is not None and final_text.strip():
        # An automatic compaction in the middle of a normal turn also sets
        # compact_outcome; the model's actual answer must win over it.
        text_out = final_text
    elif ts.get("compact_outcome"):
        text_out = ts["compact_outcome"]
    else:
        text_out = final_text if final_text is not None else t('chat_process_deliver_turn_result_4')

    progress_became_process_block = False
    user_wrote_after_progress = (
        ts["progress_msg_id"] is not None
        and latest_user_message_id(telegram_chat_id) > ts["progress_msg_id"]
    )
    if process_rich_text:
        if ts["progress_msg_id"] is not None:
            # Turn the live-progress message itself INTO the collapsible
            # process-log block, in place, instead of deleting it and
            # sending a separate new message -- one fewer message in the
            # chat, and the transition reads as "this IS what it was
            # building the whole time" rather than a swap.
            edit_rich(telegram_chat_id, ts["progress_msg_id"], process_rich_text)
            progress_became_process_block = True
        else:
            send_rich(telegram_chat_id, process_rich_text)

    final_payload = text_out or t('chat_process_deliver_turn_result_5')
    if not stopped and not ts.get("auth_failed"):
        # A sign-in failure used no tokens; an all-zero footer is just noise.
        footer = _format_turn_footer(
            state, chat_id, ts, preserve_current_session=delegated,
        )
        if footer:
            final_payload = f"{final_payload}\n\n{footer}"
    if ts["progress_msg_id"] is not None and not progress_became_process_block and user_wrote_after_progress:
        try:
            tg_call('deleteMessage', {
                'chat_id': telegram_chat_id, 'message_id': ts["progress_msg_id"],
            })
        except Exception:
            pass
        edit_message_id = None
    elif ts["progress_msg_id"] is not None and not progress_became_process_block:
        # Either there was no tool-call content at all (a plain
        # conversational turn), or there was but it already got absorbed
        # into the process block above -- either way, the live-progress
        # message is still sitting there unused. Turn IT into the final
        # answer, in place, instead of deleting it and sending a fresh
        # message (caught live 2026-08-28: that delete+resend was visibly
        # flickering -- the answer would flash as the progress message,
        # vanish, then reappear as a "new" one a beat later).
        edit_message_id = ts["progress_msg_id"]
    else:
        # A genuinely NEW message here is deliberate, not incidental: an
        # edit does not push a Telegram notification, a fresh sendMessage
        # does. Reverted 2026-08-30 -- a since-uncommitted change merged
        # the process block and the answer into one edited card to save a
        # message, which silently killed the "your answer is ready"
        # notification for every tool-using turn (the user only ever got
        # pinged by the initial "🤔 Думаю" placeholder, then nothing).
        edit_message_id = None
    # The final answer is persisted until Telegram acknowledges it, so a
    # 429/network failure is retried later instead of silently losing it.
    delivery = {
        "chat_id": telegram_chat_id,
        "text": final_payload,
        "parts": split_rich_text(final_payload),
        "next_part": 0,
        "edit_message_id": edit_message_id,
        "signal_last_turn": bool(not stopped or delegated),
        "delegated": bool(delegated),
        "stopped": bool(stopped),
        "request_id": pop_delegate_request_id(state, chat_id) if delegated else None,
        "attempts": 0,
        "next_retry_at": time.time() + DELIVERY_FIRST_RETRY_S,
        "delivery_id": uuid.uuid4().hex,
    }
    if enqueue_pending_delivery(state, chat_id, delivery):
        deliver_pending_final(state, chat_id, delivery)

    if not stopped:
        attachments = list(ts["written_files"])
        for p in extract_existing_files(text_out or ""):
            if p not in attachments:
                attachments.append(p)
        for path in attachments:
            if os.path.isfile(path):
                send_attachment(telegram_chat_id, path)

    if not is_current_proc:
        # Same reason as the session guard above: a replaced process must not
        # leave (or clear) an approval request in the session that replaced it.
        return
    if ts["denials"] and prompt:
        blocked_text = _blocked_message(ts["denials"])
        prompt_id = set_pending_prompt(
            state, chat_id, prompt, session_id=get_session(state, chat_id),
            message_text=blocked_text,
        )
        markup = {"inline_keyboard": [
            [{"text": t('chat_process_deliver_turn_result_7'), "callback_data": f"perm:o:{prompt_id}"},
             {"text": t('chat_process_deliver_turn_result_9'), "callback_data": f"perm:d:{prompt_id}"}],
            [{"text": t('chat_process_deliver_turn_result_8'), "callback_data": f"perm:s:{prompt_id}"}],
        ]}
        params = {"chat_id": telegram_chat_id, "text": blocked_text,
                  "parse_mode": "MarkdownV2", "reply_markup": markup}
        response = tg_call("sendMessage", params)
        if not response.get("ok") and response.get("error_code") != 429:
            params["text"] = strip_mdv2(blocked_text).replace("```", "")
            params.pop("parse_mode")
            tg_call("sendMessage", params)
    else:
        clear_pending_prompt(state, chat_id)


def _spinner_ticker_loop(chat_id, record, proc):
    """Keeps the live-progress message's spinner frame (see
    THINKING_SPINNER_FRAMES/_flush_draft) visibly ticking at a fixed ~1.5s
    cadence for as long as this chat is busy. _flush_draft on its own only
    fires on a real stream event (new thought/tool call/result) -- without
    this, a long gap between events (waiting on a slow tool, a backgrounded
    task, etc.) would leave the spinner frozen on one frame, looking dead
    even though work is genuinely still happening. Tied to this specific
    process's lifetime, same idea as _chat_proc_idle_reaper_loop -- exits
    as soon as this process is no longer the live one for chat_id (respawned,
    stopped, or the chat itself is idle) rather than running forever."""
    telegram_chat_id = record.get("telegram_chat_id", chat_id)
    while True:
        time.sleep(1.5)
        with chat_procs_lock:
            if chat_procs.get(chat_id, {}).get("proc") is not proc:
                return
        if proc.poll() is not None:
            return
        if chat_id not in busy_chats:
            continue
        ts = record.get("ts")
        if ts is not None and ts.get("progress_msg_id") is not None:
            try:
                _flush_draft(telegram_chat_id, ts, force=True)
            except Exception:
                pass


def _chat_reader_loop(chat_id, state, record):
    """Runs for the whole lifetime of one chat's persistent `claude`
    process -- started once by _start_chat_process, not per-turn. Parses
    every stdout line for as long as the process lives, across however
    many turns arrive on its stdin over time. A "result" event marks a
    turn's end regardless of whether it was explicitly requested (a
    prompt we just wrote to stdin) or spontaneous (a backgrounded Bash/
    Agent task finishing on its own -- confirmed live 2026-08-18 that
    this arrives on the same open stdout with zero new stdin input
    needed, which is what makes the old WAKEUP_SIGNAL_DIR workaround
    obsolete for chats running under this model)."""
    _set_chat_language(state, record.get("telegram_chat_id", chat_id))
    proc = record["proc"]
    telegram_chat_id = record.get("telegram_chat_id", chat_id)
    ts = record.get("ts") or _new_turn_accumulator(state, chat_id)
    record["ts"] = ts  # see _spinner_ticker_loop -- needs the CURRENT ts

    try:
        for raw_line in proc.stdout:
            _set_chat_language(state, telegram_chat_id)
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            timing = record.get("turn_latency")
            if timing and timing.get("event") is None:
                timing["event"] = time.monotonic()
            if ts["latency"] is None and timing:
                ts["latency"] = timing
            try:
                d = json.loads(raw_line)
            except Exception:
                # Not silently discarded on purpose -- a non-JSON line on
                # stdout is often the CLI's own plain-text error (e.g. "No
                # conversation found with session ID: ...") right before it
                # exits. Swallowing it here (as the old spawn-per-message
                # code did too) makes a real crash indistinguishable from
                # normal stream noise -- caught live 2026-08-19 debugging
                # exactly that.
                print(f"chat process ({chat_id}) non-JSON stdout: {raw_line[:500]!r}", flush=True)
                continue
            record["last_activity"] = time.time()
            # Any real stdout activity means the process is doing SOMETHING
            # right now, whether this is an explicit turn spawn_turn() already
            # marked busy, or a spontaneous continuation (a backgrounded Bash/
            # Agent task finishing on its own, per the "result" comment below)
            # that spawn_turn() was never called for -- busy_chats had no
            # code path re-adding a chat in that second case, so /stop (and
            # /status) reported "nothing running" while a spontaneous turn
            # was visibly still producing tool calls/text in Telegram (caught
            # live 2026-08-28, three consecutive false "Сейчас ничего не
            # выполняется" during exactly that window). Idempotent add here,
            # single source of truth for "clear" stays the "result" event
            # below -- this only widens WHEN busy gets set, not when it's
            # cleared.
            busy_chats.add(chat_id)

            event_type = d.get("type")

            if event_type == "system" and d.get("subtype") == "init":
                ts["current_session_id"] = d.get("session_id") or ts["current_session_id"]
                continue

            if event_type == "system" and d.get("subtype") == "status":
                # /compact (sent like any other prompt, see handle_command)
                # is a real CLI slash command, not text the model sees --
                # confirmed live 2026-08-22. It reports through this status
                # channel instead of an assistant text block, so the normal
                # "result" event for that turn carries an empty final_text
                # -- surface something useful instead of "(пусто)".
                if d.get("status") == "compacting":
                    ts["draft_thought"] = t('chat_process_chat_reader_loop_1')
                    ts["draft_cmd_label"] = None
                    ts["draft_cmd"] = None
                    ts["draft_res_blocks"] = []
                    _flush_draft(telegram_chat_id, ts, force=True)
                    # Real compaction on a large session takes MINUTES
                    # (measured ~5 min on a ~400K-token session, 2026-08-24)
                    # with zero intermediate stream events -- nothing else
                    # would touch the progress message again before
                    # compact_result finally arrives, so without a periodic
                    # re-flush the elapsed-time counter in it would just sit
                    # frozen for minutes, looking like a hang even though
                    # the message itself (a real, persisted one -- see
                    # _flush_draft) stays visible fine on its own.
                    ts["compact_done_event"] = threading.Event()
                    threading.Thread(
                        target=_compact_draft_watchdog,
                        args=(telegram_chat_id, ts, current_language.get()),
                        daemon=True,
                    ).start()
                elif "compact_result" in d:
                    if ts["compact_done_event"]:
                        ts["compact_done_event"].set()
                    if d.get("compact_result") == "failed":
                        err = d.get("compact_error") or t('chat_process_chat_reader_loop_2')
                        ts["compact_outcome"] = t('chat_process_chat_reader_loop_3', value0=err)
                    else:
                        ts["compact_outcome"] = t('chat_process_chat_reader_loop_4')
                        reset_cost_warning_baseline(state, chat_id, ts["current_session_id"])
                continue

            if event_type == "stream_event":
                ev = d.get("event", {})
                if ev.get("type") == "content_block_delta":
                    if timing and timing.get("delta") is None:
                        timing["delta"] = time.monotonic()
                    _flush_draft(telegram_chat_id, ts)
                continue

            if event_type == "assistant":
                content = d.get("message", {}).get("content", [])
                # CLI stream-json content is normally a list of typed blocks,
                # but can be a plain string (seen after /compact) -- nothing
                # to extract from that case, so treat it as empty.
                if isinstance(content, str):
                    content = []
                for block in content:
                    if block.get("type") == "tool_use":
                        name = block.get("name", "?")
                        tool_input = block.get("input", {})
                        ts["log_lines"].append(tool_call_line(name, tool_input))
                        label, content_ = draft_tool_label_and_content(name, tool_input)
                        ts["draft_cmd_label"] = label
                        ts["draft_cmd"] = _draft_clean(content_)
                        ts["draft_res_blocks"] = []
                        _flush_draft(telegram_chat_id, ts, force=True)
                        if name == "Write":
                            fp = tool_input.get("file_path")
                            if fp and not os.path.abspath(os.path.expanduser(fp)).startswith(
                                os.path.expanduser("~/.claude/") + os.sep
                            ):
                                ts["written_files"].append(fp)
                    elif block.get("type") in ("text", "thinking"):
                        text = block.get("text") or block.get("thinking") or ""
                        if text.strip():
                            if block.get("type") == "text":
                                ts["log_lines"].append(f"💬 {text}")
                                ts["last_text_log_index"] = len(ts["log_lines"]) - 1
                                ts["last_text_log_raw"] = text
                            ts["draft_thought"] = _draft_clean(text, limit=300)
                            ts["draft_cmd_label"] = None
                            ts["draft_cmd"] = None
                            ts["draft_res_blocks"] = []
                            _flush_draft(telegram_chat_id, ts, force=True)
                _flush_draft(telegram_chat_id, ts)
                continue

            if event_type == "user":
                content = d.get("message", {}).get("content", [])
                # see the "assistant" branch above for why this guard exists
                if isinstance(content, str):
                    content = []
                for block in content:
                    if block.get("type") == "tool_result":
                        is_error = block.get("is_error", False)
                        tur = d.get("tool_use_result")
                        stdout_text = tur.get("stdout") if isinstance(tur, dict) else None
                        stderr_text = tur.get("stderr") if isinstance(tur, dict) else None

                        if stdout_text is not None or stderr_text is not None:
                            stdout_text = (stdout_text or "").strip()
                            stderr_text = (stderr_text or "").strip()
                            log_parts = []
                            res_blocks = []
                            if stdout_text:
                                preview = stdout_text[:400]
                                log_parts.append(f"✅ StdOut:\n{fenced_code(preview)}")
                                res_blocks.append(("✅ StdOut", _draft_clean(preview)))
                            if stderr_text:
                                preview = stderr_text[:400]
                                log_parts.append(f"❌ StdErr:\n{fenced_code(preview)}")
                                res_blocks.append(("❌ StdErr", _draft_clean(preview)))
                            if not log_parts:
                                icon = "❌" if is_error else "✅"
                                log_parts.append(t('chat_process_chat_reader_loop_5', value0=icon))
                            ts["log_lines"].append("\n".join(log_parts))
                            ts["draft_res_blocks"] = res_blocks
                        else:
                            result_content = block.get("content", "")
                            if isinstance(result_content, list):
                                result_content = " ".join(
                                    c.get("text", "") for c in result_content if isinstance(c, dict)
                                )
                            result_content = str(result_content)

                            exit_match = (
                                re.match(r"^Exit code (\d+)\n?(.*)$", result_content, re.DOTALL)
                                if is_error else None
                            )
                            log_parts = []
                            res_blocks = []
                            if exit_match:
                                exit_code, output = exit_match.group(1), exit_match.group(2).strip()
                                if output:
                                    preview = output[:400]
                                    log_parts.append(f"✅ StdOut:\n{fenced_code(preview)}")
                                    res_blocks.append(("✅ StdOut", _draft_clean(preview)))
                                log_parts.append(f"❌ StdErr:\n{fenced_code(f'Exit code {exit_code}')}")
                                res_blocks.append(("❌ StdErr", f"Exit code {exit_code}"))
                            else:
                                icon = "❌" if is_error else "✅"
                                label = f"{icon} {t('chat_process_chat_reader_loop_6') if is_error else t('chat_process_chat_reader_loop_7')}"
                                preview = result_content.strip()[:400]
                                log_parts.append(f"{label}:\n{fenced_code(preview)}")
                                res_blocks.append((label, _draft_clean(preview)))
                            ts["log_lines"].append("\n".join(log_parts))
                            ts["draft_res_blocks"] = res_blocks
                        _flush_draft(telegram_chat_id, ts, force=True)
                continue

            if event_type == "result":
                ts["current_session_id"] = d.get("session_id") or ts["current_session_id"]
                ts["final_text"] = d.get("result", "")
                ts["auth_failed"] = is_auth_failure(d)
                ts["last_usage"] = d.get("usage") or {}
                ts["denials"].extend(d.get("permission_denials") or [])
                add_usage(
                    state,
                    chat_id,
                    ts["current_session_id"],
                    d,
                    notify_chat_id=telegram_chat_id,
                )
                with record["write_lock"]:
                    prompt = record["original_prompt"]
                    record["original_prompt"] = None
                    record["turn_latency"] = None
                try:
                    _deliver_turn_result(
                        chat_id,
                        state,
                        ts,
                        prompt,
                        proc,
                        stopped=False,
                        output_chat_id=telegram_chat_id,
                        delegated=record.get("delegated", False),
                    )
                except Exception:
                    print(traceback.format_exc()[-1500:], flush=True)
                if record.get("close_after_turn"):
                    # A per-turn secret must not remain in a warm persistent
                    # process after its delegated result has been delivered.
                    _stop_chat_process(chat_id)
                    return
                with record["write_lock"]:
                    ts = _new_turn_accumulator(state, chat_id)
                    record["ts"] = ts
                    with chat_procs_lock:
                        if chat_procs.get(chat_id, {}).get("proc") is proc:
                            busy_chats.discard(chat_id)
                continue
    except Exception:
        print(f"chat_reader error ({chat_id}):\n" + traceback.format_exc()[-1500:], flush=True)
    finally:
        with record["write_lock"]:
            original_prompt = record["original_prompt"]
            record["original_prompt"] = None
            if ts["latency"] is None:
                ts["latency"] = record.get("turn_latency")
        if original_prompt is not None:
            # Process ended (killed via /stop, torn down for a settings
            # change, or crashed) while a turn was genuinely in flight --
            # delivers the same "⏹ Остановлено" UX the old spawn-per-
            # message model gave on /stop. If there was no pending turn
            # (e.g. the idle reaper stopped a genuinely idle process),
            # there's nothing to report.
            try:
                with chat_procs_lock:
                    active = chat_procs.get(chat_id, {}).get("proc") is proc
                if tenant_isolated(telegram_chat_id) and active and proc.poll() not in (None, 0):
                    _log_turn_latency(chat_id, ts)
                    print(f"Tenant process exited for {chat_id}: {proc.returncode}", flush=True)
                    message = t('tenant_unavailable')
                    send_message(telegram_chat_id, message)
                    if record.get("delegated"):
                        write_last_turn(telegram_chat_id, message, delegated=True)
                        write_request_result(pop_delegate_request_id(state, chat_id), message, ok=False)
                else:
                    _deliver_turn_result(
                        chat_id,
                        state,
                        ts,
                        original_prompt,
                        proc,
                        stopped=True,
                        output_chat_id=telegram_chat_id,
                        delegated=record.get("delegated", False),
                    )
            except Exception:
                print(traceback.format_exc()[-1500:], flush=True)
        with chat_procs_lock:
            if chat_procs.get(chat_id, {}).get("proc") is proc:
                chat_procs.pop(chat_id, None)
                busy_chats.discard(chat_id)
        if proc.poll() is None:
            proc.kill()


def _chat_process_signature(model, effort, permission_mode, workspace, config_dir):
    return (model, effort, permission_mode, workspace, config_dir)


def _start_chat_process(
    chat_id, model, effort, permission_mode, workspace, config_dir, session_id, state,
    output_chat_id=None, delegated=False, extra_env=None,
):
    telegram_chat_id = chat_id if output_chat_id is None else output_chat_id
    args = [
        CLAUDE_BIN,
        "-p",
        "--input-format=stream-json",
        "--output-format=stream-json",
        "--include-partial-messages",
        "--verbose",
    ]
    if permission_mode and permission_mode != "bypass":
        args.append(f"--permission-mode={permission_mode}")
    else:
        args.append("--dangerously-skip-permissions")
    if session_id:
        args.append(f"--resume={session_id}")
    if model:
        args.append(f"--model={model}")
    if effort:
        args.append(f"--effort={effort}")

    isolated = tenant_isolated(telegram_chat_id)
    if isolated:
        kind, _ = tenant_target(chat_id)
        forwarded = dict(extra_env or {})
        forwarded["CHAT_ID"] = str(telegram_chat_id)
        forwarded["CLAUDE_TELEGRAM_OUTBOX"] = tenant_file_outbox(chat_id)
        argv = tenant_run_argv(chat_id, kind, cwd=workspace or "workspace",
                               env=forwarded, args=args[1:])
        process_cwd = "/"
        process_env = {"PATH": "/usr/bin:/bin"}
    else:
        argv = [args[0], "--append-system-prompt-file",
                session_title_prompt_path(chat_id), *args[1:]]
        process_cwd = workspace or WORKDIR
        process_env = claude_env(config_dir, telegram_chat_id, extra_env=extra_env)
    proc = subprocess.Popen(
        argv,
        cwd=process_cwd,
        env=process_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    record = {
        "proc": proc,
        "signature": _chat_process_signature(model, effort, permission_mode, workspace, config_dir),
        "last_activity": time.time(),
        "started_monotonic": time.monotonic(),
        "original_prompt": None,
        "write_lock": threading.Lock(),
        "ts": _new_turn_accumulator(state, chat_id),
        "telegram_chat_id": telegram_chat_id,
        "delegated": delegated,
        "close_after_turn": bool(extra_env),
    }
    with chat_procs_lock:
        chat_procs[chat_id] = record
    threading.Thread(target=_chat_reader_loop, args=(chat_id, state, record), daemon=True).start()
    return record


def _stop_chat_process(chat_id):
    """Tears down chat_id's persistent process, if any. Safe to call any
    time, including when there's no live process (no-op) or mid-turn
    (the reader thread's own finally-block delivers the "⏹ Остановлено"
    message once it notices the stdout stream ended)."""
    with chat_procs_lock:
        record = chat_procs.pop(chat_id, None)
        if record:
            busy_chats.discard(chat_id)
    if not record:
        return
    proc = record["proc"]
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def _take_attachment_progress_message(chat_id, telegram_chat_id):
    """Transfer the current attachment bubble to a turn or injection."""
    with pending_progress_lock:
        msg_id = pending_progress_msg_ids.pop(chat_id, None)
        batch = attachment_statuses.get(telegram_chat_id)
        if batch and batch['status_msg_id'] == msg_id and msg_id is not None:
            attachment_statuses.pop(telegram_chat_id, None)
    return msg_id


def _discard_attachment_status(chat_id, telegram_chat_id, stale_after=None, preserve_pending=False):
    """Remove a completed bubble that no turn will take, or one left idle too long."""
    process_keys = {chat_id, telegram_chat_id, delegate_key(telegram_chat_id)}
    with intake_lock:
        if intake_queues.get(telegram_chat_id):
            return False
        if preserve_pending:
            with pending_batches_lock:
                if any(pending_batches.get(key) for key in process_keys):
                    return False
        with pending_progress_lock:
            batch = attachment_statuses.get(telegram_chat_id)
            if not batch or batch['done'] < batch['total']:
                return False
            if stale_after is not None and time.monotonic() - batch['last_activity'] <= stale_after:
                return False
            msg_id = batch['status_msg_id']
            attachment_statuses.pop(telegram_chat_id, None)
            if msg_id is not None:
                for key in process_keys:
                    if pending_progress_msg_ids.get(key) == msg_id:
                        pending_progress_msg_ids.pop(key, None)
    if msg_id is not None:
        tg_call('deleteMessage', {'chat_id': telegram_chat_id, 'message_id': msg_id})
    return True


def _finalize_orphaned_progress_message(chat_id, telegram_chat_id):
    """Finish an attachment bubble injected into a turn already in progress."""
    msg_id = _take_attachment_progress_message(chat_id, telegram_chat_id)
    if msg_id is not None:
        tg_call(
            "editMessageText",
            {
                "chat_id": telegram_chat_id, "message_id": msg_id,
                "text": t('chat_process_attachment_merged'),
            },
        )


def _ensure_chat_process(
    chat_id, model, effort, permission_mode, workspace, config_dir, state,
    output_chat_id=None, delegated=False, extra_env=None,
):
    """Returns a live process record for chat_id, starting or restarting
    one if needed. A restart is needed if there's no process yet, the
    previous one died, or /model, /effort, /mode, or /workspace changed since it
    was started (those are CLI flags, fixed for a process's lifetime --
    changing them means killing and respawning with --resume onto the
    same session so only the flags change, not the conversation)."""
    wanted_sig = _chat_process_signature(model, effort, permission_mode, workspace, config_dir)
    with chat_procs_lock:
        record = chat_procs.get(chat_id)
    if (
        record
        and not extra_env
        and record["proc"].poll() is None
        and record["signature"] == wanted_sig
    ):
        return record
    if record:
        _stop_chat_process(chat_id)
    session_id = get_session(state, chat_id)
    return _start_chat_process(
        chat_id,
        model,
        effort,
        permission_mode,
        workspace,
        config_dir,
        session_id,
        state,
        output_chat_id=output_chat_id,
        delegated=delegated,
        extra_env=extra_env,
    )


def send_turn_to_chat_process(
    chat_id, prompt, state, model=None, effort=None, permission_mode=None, workspace=None, config_dir=None,
    output_chat_id=None, delegated=False, extra_env=None, received_at=None,
):
    """Non-blocking: ensures chat_id's persistent process is up (spawning
    or respawning it if needed) and writes `prompt` onto its stdin as one
    stream-json user-message event. Delivery of the eventual reply --
    progress draft, final answer, attachments, denial handling -- all
    happens asynchronously in that chat's _chat_reader_loop thread, not
    here; this returns as soon as the write itself succeeds.

    permission_mode: None (or "bypass") -> --dangerously-skip-permissions
    (current default, unchanged). Any other value -> --permission-mode <mode>,
    which can produce real permission_denials in the result event.
    """
    record = _ensure_chat_process(
        chat_id,
        model,
        effort,
        permission_mode,
        workspace,
        config_dir,
        state,
        output_chat_id=output_chat_id,
        delegated=delegated,
        extra_env=extra_env,
    )
    content = [{"type": "text", "text": prompt}]
    if title_reminder_for_next_turn(state, chat_id):
        content.append({"type": "text", "text": SESSION_TITLE_NOTE})
    msg = {"type": "user", "message": {"role": "user", "content": content}}
    with record["write_lock"]:
        # Mid-turn user messages are injected into the live turn too, but
        # denial/retry and interrupted-turn UX must stay tied to the prompt
        # that STARTED that turn, not whichever injection happened last.
        new_turn = record["original_prompt"] is None
        if new_turn:
            progress_msg_id = _take_attachment_progress_message(chat_id, output_chat_id or chat_id)
            if progress_msg_id is not None:
                ts = record["ts"]
                with ts["progress_lock"]:
                    ts["progress_msg_id"] = progress_msg_id
                    ts["progress_attempted"] = True
            record["original_prompt"] = prompt
        else:
            _finalize_orphaned_progress_message(chat_id, output_chat_id or chat_id)
            content.append({"type": "text", "text": MID_TURN_NOTE})
        record["last_activity"] = time.time()
        encoded = json.dumps(msg) + "\n"
        if new_turn:
            write_at = time.monotonic()
            record["turn_latency"] = {
                "recv": received_at, "write": write_at, "event": None,
                "delta": None, "card": None,
                "process_age": write_at - record["started_monotonic"],
            }
        record["proc"].stdin.write(encoded)
        record["proc"].stdin.flush()
    record_title_turn(state, chat_id)


def _chat_proc_idle_reaper_loop():
    """Reaps a chat's persistent process after CHAT_PROC_IDLE_TIMEOUT_S of
    inactivity -- hygiene against unbounded long-idle MCP connections/fds,
    not a cost-saving measure (RAM is not the constraint on this host, see
    chat_procs comment). Only ever touches a chat that's currently NOT
    mid-turn, so it can't race a real turn -- if a message arrives right
    after a chat gets reaped, that chat's next _ensure_chat_process call
    just respawns it, same as after any other restart."""
    while True:
        time.sleep(300)
        now = time.time()
        with chat_procs_lock:
            stale = [
                cid for cid, rec in chat_procs.items()
                if cid not in busy_chats
                and now - rec.get("last_activity", now) > CHAT_PROC_IDLE_TIMEOUT_S
            ]
        for cid in stale:
            _stop_chat_process(cid)


def _shutdown_chat_processes(*_args):
    """SIGTERM handler (systemd sends this on `systemctl restart`). Plain
    subprocess children do NOT get signalled automatically when their
    parent dies -- without this they'd become orphaned but keep running,
    leaking `claude` processes across every restart and potentially
    fighting a freshly started bridge.py over the same --resume session
    id. Best-effort and bounded (_stop_chat_process itself caps at a 5s
    wait per process before kill -9) so a restart can't hang forever on
    a stuck child."""
    with chat_procs_lock:
        chat_ids = list(chat_procs.keys())
    for cid in chat_ids:
        _stop_chat_process(cid)
    sys.exit(0)
