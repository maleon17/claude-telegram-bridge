"""An attachment injected into an active turn finalizes its status bubble."""

import os
import sys
import tempfile
import io
import time
import threading


TMP = tempfile.mkdtemp(prefix="breaker_attachment_progress_")
os.environ["TELEGRAM_BOT_TOKEN"] = "000000:FAKE-NOT-A-REAL-TOKEN-xxxxxxxxxxxxxxxxxxxxxxx"
os.environ["OWNER_ID"] = "1000000001"
os.environ["BRIDGE_STATE_FILE"] = os.path.join(TMP, "state.json")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chat_process  # noqa: E402
import runtime  # noqa: E402
from strings import current_language  # noqa: E402


class _FakeProc:
    def poll(self):
        return None  # still alive


def _signature():
    return chat_process._chat_process_signature(None, None, None, None, None)


def main():
    current_language.set("ru")
    chat_id = "live-chat"
    state = {"1000000001": {"language": "ru"}}
    calls = []
    original_tg_call = chat_process.tg_call
    chat_process.tg_call = lambda method, params: calls.append((method, params)) or {"ok": True}
    try:
        proc = _FakeProc()
        proc.stdin = io.StringIO()
        record = {
            "proc": proc, "signature": _signature(),
            "write_lock": threading.Lock(), "original_prompt": "already running",
            "last_activity": time.time(), "started_monotonic": time.monotonic(),
            "ts": chat_process._new_turn_accumulator(state, chat_id),
        }
        with runtime.chat_procs_lock:
            runtime.chat_procs[chat_id] = record

        # Case 1: an attachment status message is pending for this chat when
        # a prompt gets injected into the already-live process.
        with runtime.pending_progress_lock:
            runtime.pending_progress_msg_ids[chat_id] = 555
        old_title = chat_process.title_reminder_for_next_turn
        old_record = chat_process.record_title_turn
        chat_process.title_reminder_for_next_turn = lambda *a: False
        chat_process.record_title_turn = lambda *a: None
        try:
            chat_process.send_turn_to_chat_process(chat_id, "attachment", state, output_chat_id=987654)
        finally:
            chat_process.title_reminder_for_next_turn = old_title
            chat_process.record_title_turn = old_record
        assert calls == [(
            "editMessageText",
            {
                "chat_id": 987654, "message_id": 555,
                "text": "✅ Вложение получено — добавлено к текущему ходу.",
            },
        )], f"expected the orphaned progress message to be finalized, got {calls!r}"
        with runtime.pending_progress_lock:
            assert chat_id not in runtime.pending_progress_msg_ids, \
                "finalized message_id must be popped, not left for a later turn to reuse"

        # Case 2: the ordinary case -- no attachment, nothing pending, reuse
        # must not send a spurious edit.
        calls.clear()
        chat_process._ensure_chat_process(
            chat_id, None, None, None, None, None, state, output_chat_id=987654,
        )
        assert calls == [], f"reuse without a pending progress message must not call the API, got {calls!r}"
    finally:
        chat_process.tg_call = original_tg_call
        with runtime.chat_procs_lock:
            runtime.chat_procs.pop(chat_id, None)
        with runtime.pending_progress_lock:
            runtime.pending_progress_msg_ids.pop(chat_id, None)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"STILL BROKEN: {exc}")
        raise SystemExit(1)
    else:
        print("CLOSED: an injected turn finalizes its chat's orphaned attachment-progress message.")
        raise SystemExit(0)
