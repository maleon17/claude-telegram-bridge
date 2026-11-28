"""Hermetic approval buttons, formatting, transport, and command fallback tests."""

import contextlib
import io
import os
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TEST_DIR = tempfile.mkdtemp(prefix="permission-buttons-")
os.environ["TELEGRAM_BOT_TOKEN"] = "000000:FAKE-NOT-A-REAL-TOKEN-xxxxxxxxxxxxxxxxxxxxxxx"
os.environ["OWNER_ID"] = "1000000001"
os.environ["BRIDGE_STATE_FILE"] = os.path.join(TEST_DIR, "state.json")
os.environ["BRIDGE_PEOPLE_FILE"] = os.path.join(TEST_DIR, "people.json")
os.environ.pop("TELEGRAM_API_URL", None)

import bridge  # noqa: E402
import chat_process  # noqa: E402
import handlers  # noqa: E402
import runtime  # noqa: E402
import state_store  # noqa: E402
import telegram_api  # noqa: E402
from strings import t  # noqa: E402


def fake_call(calls):
    def call(method, params=None, **_kw):
        calls.append((method, params))
        return {"ok": True, "result": {"message_id": 33}}
    return call


def callback(action, token, user=1000000001):
    return {
        "id": "callback-1", "data": f"perm:{action}:{token}",
        "from": {"id": user},
        "message": {"message_id": 33, "chat": {"id": 1000000001}, "text": "Blocked"},
    }


def test_message_format_and_keyboard():
    command = "echo first\necho ``` and \\ backslash\n" + "x" * 1500
    denials = [{"tool_name": "Bash", "tool_input": {"command": command}}]
    rendered = chat_process._blocked_message(denials)
    assert "echo first\necho" in rendered
    assert "\\`\\`\\`" in rendered
    assert "\\\\ backslash" in rendered
    assert "…" in rendered and str(len(command)) in rendered
    assert '"command"' not in rendered
    many = [{"tool_name": "Bash", "tool_input": {"command": "a" * 1300}} for _ in range(10)]
    assert len(chat_process._blocked_message(many)) < 4096
    emoji = [{"tool_name": "Bash", "tool_input": {"command": "🚀" * 1500}} for _ in range(10)]
    assert len(chat_process._blocked_message(emoji).encode("utf-16-le")) // 2 < 4096
    small = [{"tool_name": "Read", "tool_input": {"path": f"/tmp/{i}"}} for i in range(10)]
    assert chat_process._blocked_message(small).count("Read") == 10
    assert '"path"' in chat_process._blocked_message(small)

    state = {}
    proc = object()
    ts = chat_process._new_turn_accumulator(state, 1000000001)
    ts["denials"] = denials
    ts["final_text"] = "done"
    calls = []
    runtime.chat_procs[1000000001] = {"proc": proc}
    try:
        with patch.object(chat_process, "tg_call", fake_call(calls)), \
             patch.object(chat_process, "deliver_pending_final", lambda *a: None), \
             patch.object(chat_process, "_format_turn_footer", lambda *a, **kw: ""):
            chat_process._deliver_turn_result(1000000001, state, ts, "prompt", proc)
    finally:
        runtime.chat_procs.pop(1000000001, None)
    sent = [(method, params) for method, params in calls if method == "sendMessage"]
    assert len(sent) == 1
    params = sent[0][1]
    assert params["parse_mode"] == "MarkdownV2"
    assert params["text"] == rendered
    token = state["1000000001"]["pending_prompt_id"]
    rows = params["reply_markup"]["inline_keyboard"]
    assert [[b["callback_data"] for b in row] for row in rows] == [
        [f"perm:o:{token}", f"perm:d:{token}"], [f"perm:s:{token}"],
    ]
    assert max(len(b["callback_data"].encode()) for row in rows for b in row) <= 64
    print("[format] readable fenced commands and bounded message with attached keyboard")


def test_callbacks():
    for action in "osd":
        state = {}
        state_store.set_session(state, 1000000001, "session-1")
        state_store.set_permission_mode(state, 1000000001, "default")
        token = state_store.set_pending_prompt(
            state, 1000000001, "prompt", session_id="session-1", message_text="Blocked",
        )
        calls, turns = [], []
        with patch.object(handlers.people, "is_allowed", lambda user: user == 1000000001), \
             patch.object(handlers, "tg_call", fake_call(calls)), \
             patch.object(handlers, "spawn_turn", lambda *a, **kw: turns.append((a, kw))):
            handlers.handle_callback_query(callback(action, token), state)
            handlers.handle_callback_query(callback(action, token), state)
        assert state_store.get_pending_prompt(state, 1000000001) is None
        assert len(turns) == (0 if action == "d" else 1)
        assert sum(method == "editMessageText" for method, _ in calls) == 1
        assert sum(method == "editMessageReplyMarkup" for method, _ in calls) == 1
        assert "permission_stale" not in [params for _, params in calls]
        assert any(method == "answerCallbackQuery" for method, _ in calls)
        result = next(params for method, params in calls if method == "editMessageText")
        assert t({"o": "permission_result_once", "s": "permission_result_session",
                  "d": "permission_result_deny"}[action])[:1] in result["text"]
        if action == "o":
            assert turns[0][1]["force_permission_mode"] == "bypass"
        if action == "s":
            assert state_store.get_permission_mode(state, 1000000001) is None
        else:
            assert state_store.get_permission_mode(state, 1000000001) == "default"

    state = {}
    state_store.set_session(state, 1000000001, "session-1")
    old = state_store.set_pending_prompt(state, 1000000001, "old", session_id="session-1")
    new = state_store.set_pending_prompt(state, 1000000001, "new", session_id="session-1")
    calls = []
    with patch.object(handlers.people, "is_allowed", lambda user: user == 1000000001), \
         patch.object(handlers, "tg_call", fake_call(calls)), \
         patch.object(handlers, "spawn_turn", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("spawned"))):
        handlers.handle_callback_query(callback("o", old), state)
        handlers.handle_callback_query(callback("o", new, user=999), state)
        handlers.handle_callback_query(callback("o", "bad"), state)
    assert state_store.get_pending_prompt(state, 1000000001) == "new"
    assert any(method == "editMessageReplyMarkup" for method, _ in calls)
    state_store.set_session(state, 1000000001, "session-2")
    with patch.object(handlers.people, "is_allowed", lambda user: True), \
         patch.object(handlers, "tg_call", fake_call(calls)):
        handlers.handle_callback_query(callback("o", new), state)
    assert state_store.get_pending_prompt(state, 1000000001) is None

    state = {}
    token = state_store.set_pending_prompt(state, 1000000001, "race")
    turns = []
    gate = threading.Barrier(3)
    def press():
        gate.wait()
        handlers.handle_callback_query(callback("o", token), state)
    with patch.object(handlers.people, "is_allowed", lambda user: True), \
         patch.object(handlers, "tg_call", lambda *a, **kw: {"ok": True}), \
         patch.object(handlers, "spawn_turn", lambda *a, **kw: turns.append(a)):
        workers = [threading.Thread(target=press) for _ in range(2)]
        for worker in workers:
            worker.start()
        gate.wait()
        for worker in workers:
            worker.join()
    assert len(turns) == 1
    print("[callback] three actions, stale tokens, authorization, and repeated taps")


def test_commands_and_transport():
    for command, action in (("/approve", "o"), ("/approve session", "s"), ("/deny", "d")):
        state = {"1000000001": {"account_status": "ready"}}
        state_store.set_pending_prompt(state, 1000000001, "retry")
        turns, messages = [], []
        msg = {"chat": {"id": 1000000001}, "from": {"id": 1000000001}, "text": command}
        with patch.object(bridge, "handle_whitelist_message", lambda *a: False), \
             patch.object(bridge, "handle_onboarding", lambda *a: False), \
             patch.object(bridge, "handle_persona_reply", lambda *a: False), \
             patch.object(handlers, "spawn_turn", lambda *a, **kw: turns.append((a, kw))), \
             patch.object(bridge, "send_message", lambda *a, **kw: messages.append(a)):
            bridge._process_message(msg, state)
        assert state_store.get_pending_prompt(state, 1000000001) is None
        assert len(turns) == (0 if action == "d" else 1)
        assert messages

    calls = []
    def reject_markdown(method, params=None, **kw):
        calls.append((method, params.copy()))
        return {"ok": False, "description": "bad markdown"} if "parse_mode" in params else {"ok": True}
    with patch.object(telegram_api, "tg_call", reject_markdown):
        telegram_api.send_message(1, "small", reply_markup={"inline_keyboard": [[{"text": "x", "callback_data": "x"}]]})
        assert calls[-1][1]["reply_markup"] == calls[-2][1]["reply_markup"]
        calls.clear()
        telegram_api.send_message_chunked(1, "a" * 5000, reply_markup={"inline_keyboard": []})
        assert "reply_markup" not in calls[0][1]
        assert calls[-1][1]["reply_markup"] == {"inline_keyboard": []}
    print("[fallback] text commands and keyboard-preserving Telegram fallbacks")


def test_latency_once():
    timing = {"recv": 1.0, "write": 2.0, "event": 2.1, "delta": 2.2,
              "card": 2.3, "process_age": 5.0}
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        chat_process._log_turn_latency(7, {"latency": timing})
        chat_process._log_turn_latency(7, {"latency": timing})
    assert output.getvalue().count("turn-latency") == 1
    assert "recv_to_write=1000" in output.getvalue()
    reused = chat_process._new_turn_accumulator({}, 8)
    reused["progress_msg_id"] = 33
    reused["latency"] = {"card": None}
    with patch.object(chat_process, "tg_call", lambda *a, **kw: {"ok": True}):
        chat_process._flush_draft(8, reused, force=True)
    assert reused["latency"]["card"] is not None
    print("[latency] one complete measurement line per turn")


if __name__ == "__main__":
    test_message_format_and_keyboard()
    test_callbacks()
    test_commands_and_transport()
    test_latency_once()
    print("CLOSED: permission buttons")
