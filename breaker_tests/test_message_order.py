"""Message ordering across injected prompts, progress cards, and delivery retries."""
import io
import json
import os
import sys
import tempfile
import threading
from unittest.mock import patch

_tmp = tempfile.mkdtemp(prefix="breaker_message_order_")
os.environ.update(TELEGRAM_BOT_TOKEN="fake", OWNER_ID="1000000001",
                  BRIDGE_STATE_FILE=os.path.join(_tmp, "state.json"),
                  BRIDGE_ISOLATED_MCP_DIR=os.path.join(_tmp, "no-mcp"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chat_process  # noqa: E402
import runtime  # noqa: E402
import state_store  # noqa: E402


def test_mid_turn_note():
    state = {}
    proc = type("Proc", (), {"stdin": io.StringIO()})()
    record = {"proc": proc, "write_lock": threading.Lock(), "original_prompt": None,
              "started_monotonic": 0, "ts": chat_process._new_turn_accumulator(state, "1")}
    with patch.object(chat_process, "_ensure_chat_process", return_value=record), \
            patch.object(chat_process, "title_reminder_for_next_turn", side_effect=[True, True]), \
            patch.object(chat_process, "record_title_turn"), \
            patch.object(chat_process, "_finalize_orphaned_progress_message"), \
            patch.object(chat_process, "_take_attachment_progress_message", return_value=None):
        chat_process.send_turn_to_chat_process("1", "first", state)
        chat_process.send_turn_to_chat_process("1", "second", state)
    first, second = [json.loads(row)["message"]["content"] for row in proc.stdin.getvalue().splitlines()]
    assert first == [{"type": "text", "text": "first"}, {"type": "text", "text": runtime.SESSION_TITLE_NOTE}]
    assert second == [{"type": "text", "text": "second"},
                      {"type": "text", "text": runtime.SESSION_TITLE_NOTE},
                      {"type": "text", "text": runtime.MID_TURN_NOTE}]


def test_progress_order():
    for kind, newer, process, expected_edit in (
        ("normal", False, False, 50),
        ("normal", True, False, None),
        ("normal", True, True, None),
        ("attachment", True, False, None),
    ):
        state = {}
        chat = f"chat-{kind}-{newer}-{process}"
        ts = chat_process._new_turn_accumulator(state, chat)
        if kind == "attachment":
            record = {"proc": type("Proc", (), {"stdin": io.StringIO()})(),
                      "write_lock": threading.Lock(), "original_prompt": None,
                      "started_monotonic": 0, "ts": ts}
            runtime.pending_progress_msg_ids[chat] = 50
            with patch.object(chat_process, "_ensure_chat_process", return_value=record), \
                    patch.object(chat_process, "title_reminder_for_next_turn", return_value=False), \
                    patch.object(chat_process, "record_title_turn"):
                chat_process.send_turn_to_chat_process(chat, "attachment", state)
            assert chat not in runtime.pending_progress_msg_ids
            assert ts["progress_msg_id"] == 50
        else:
            ts["progress_msg_id"] = 50
        ts["final_text"] = "answer"
        if process:
            ts["log_lines"] = ["tool call"]
        if newer:
            runtime.remember_user_message(chat, 51)
        deleted, sent, edited = [], [], []
        with patch.object(chat_process, "_format_turn_footer", return_value=""), \
                patch.object(chat_process, "tg_call", side_effect=lambda *a: deleted.append(a) or {"ok": True}), \
                patch.object(chat_process, "send_rich", side_effect=lambda *a: sent.append(a) or {"ok": True}), \
                patch.object(chat_process, "edit_rich", side_effect=lambda *a: edited.append(a) or {"ok": True}):
            chat_process._deliver_turn_result(chat, state, ts, "prompt", object())
        assert [args[0] for args in deleted] == (["deleteMessage"] if newer and not process else [])
        assert len(sent) == (0 if expected_edit else 1)
        assert len(edited) == (1 if expected_edit or process else 0)
        if expected_edit:
            assert edited[0][1] == expected_edit
        if process:
            assert edited[0][1] == 50


def test_pending_queue_and_legacy_head():
    state = {"chat": {"pending_delivery": {"chat_id": "chat", "text": "first",
                                                   "parts": ["first"], "next_part": 0,
                                                   "next_retry_at": 0}}}
    first = state_store.pending_deliveries(state)[0][1]
    second = {"chat_id": "chat", "text": "second", "parts": ["second"],
              "next_part": 0, "next_retry_at": 0}
    assert not state_store.enqueue_pending_delivery(state, "chat", second)
    assert state["chat"]["pending_delivery_queue"] == [second]
    sent = []
    with patch.object(chat_process, "send_rich", side_effect=lambda _, text: sent.append(text) or
                     ({"ok": False, "error_code": 429} if len(sent) == 1 else {"ok": True})):
        assert chat_process.deliver_pending_final(state, "chat", first) is False
        assert sent == ["first"]
        assert state["chat"]["pending_delivery"]["text"] == "first"
        assert state["chat"]["pending_delivery_queue"] == [second]
        state["chat"]["pending_delivery"]["next_retry_at"] = 0
        chat_process.retry_pending_finals(state)
        assert state["chat"]["pending_delivery"]["text"] == "second"
        assert chat_process.deliver_pending_final(state, "chat", first) is False
        chat_process.retry_pending_finals(state)  # the watcher picks up the promoted head
    assert sent == ["first", "first", "second"]
    assert "pending_delivery" not in state["chat"]
    assert "pending_delivery_queue" not in state["chat"]


def test_giving_up_promotes_next():
    state = {}
    first = {"chat_id": "chat", "text": "first", "parts": ["first"],
             "next_part": 0, "next_retry_at": 0}
    second = {"chat_id": "chat", "text": "second", "parts": ["second"],
              "next_part": 0, "next_retry_at": 1000000000000}
    state_store.enqueue_pending_delivery(state, "chat", first)
    state_store.enqueue_pending_delivery(state, "chat", second)
    sent = []
    with patch.object(chat_process, "DELIVERY_MAX_ATTEMPTS", 1), \
            patch.object(chat_process, "send_rich", side_effect=lambda _, text: sent.append(text) or
                         ({"ok": False} if text == "first" else {"ok": True})):
        chat_process.retry_pending_finals(state)
        assert state["chat"]["pending_delivery"]["text"] == "second"
        assert state["chat"]["pending_delivery"]["next_retry_at"] == 0
        chat_process.retry_pending_finals(state)
    assert sent == ["first", "second"]
    assert state["chat"] == {}


def test_single_delivery_unchanged():
    state = {}
    delivery = {"chat_id": "chat", "text": "answer", "parts": ["answer"],
                "next_part": 0, "edit_message_id": 7, "next_retry_at": 0}
    assert state_store.enqueue_pending_delivery(state, "chat", delivery)
    edited = []
    with patch.object(chat_process, "edit_rich", side_effect=lambda *a: edited.append(a) or {"ok": True}):
        assert chat_process.deliver_pending_final(state, "chat", delivery)
    assert edited == [("chat", 7, "answer")]
    assert state["chat"] == {}


if __name__ == "__main__":
    test_mid_turn_note()
    test_progress_order()
    test_pending_queue_and_legacy_head()
    test_giving_up_promotes_next()
    test_single_delivery_unchanged()
    print("CLOSED: message order and delivery queue")
