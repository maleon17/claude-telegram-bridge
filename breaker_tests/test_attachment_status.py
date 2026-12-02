"""Hermetic coverage for one local Bot API status bubble per attachment burst."""

import io
import os
import sys
import tempfile
import threading
import time
from contextlib import ExitStack


TMP = tempfile.mkdtemp(prefix="breaker_attachment_status_")
os.environ["TELEGRAM_BOT_TOKEN"] = "000000:FAKE-NOT-A-REAL-TOKEN-xxxxxxxxxxxxxxxxxxxxxxx"
os.environ["OWNER_ID"] = "1000000001"
os.environ["BRIDGE_STATE_FILE"] = os.path.join(TMP, "state.json")
os.environ["TELEGRAM_API_URL"] = "http://127.0.0.1:8081/"
os.environ["BRIDGE_ISOLATION"] = "off"
os.environ["BRIDGE_TENANT_CONTROL_DIR"] = os.path.join(TMP, "control")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402
import chat_process  # noqa: E402
import handlers  # noqa: E402
import runtime  # noqa: E402
from strings import STRINGS  # noqa: E402


class Replace:
    def __init__(self, obj, **changes):
        self.obj, self.changes = obj, changes

    def __enter__(self):
        self.old = {key: getattr(self.obj, key) for key in self.changes}
        for key, value in self.changes.items():
            setattr(self.obj, key, value)
        return self

    def __exit__(self, *_):
        for key, value in self.old.items():
            setattr(self.obj, key, value)


class FakeProc:
    def __init__(self):
        self.stdin = io.StringIO()

    def poll(self):
        return None


class FakeThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


class InlineThread:
    def __init__(self, target, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def message(chat_id, file_id=None):
    result = {"chat": {"id": chat_id}, "from": {"id": "1000000001"}}
    if file_id:
        result["document"] = {"file_id": file_id, "file_name": file_id + ".txt"}
    else:
        result["text"] = "hello"
    return result


def record(chat_id, active=False):
    return {
        "proc": FakeProc(), "signature": chat_process._chat_process_signature(None, None, None, None, None),
        "write_lock": threading.Lock(), "original_prompt": "running" if active else None,
        "started_monotonic": time.monotonic(), "last_activity": time.time(),
        "ts": chat_process._new_turn_accumulator({}, chat_id),
    }


def main():
    chat_id = "1000000002"
    state = {"1000000001": {"language": "ru"}}
    calls, prompts = [], []
    next_id = [100]
    arrival_edit = threading.Event()
    release = None

    def tg_call(method, params):
        calls.append((method, dict(params)))
        if method == "editMessageText" and params.get("text") == "📥 Загружаю вложение (3/4)…":
            arrival_edit.set()
        if method == "sendMessage":
            next_id[0] += 1
            return {"ok": True, "result": {"message_id": next_id[0]}}
        return {"ok": True}

    def enqueue_all(items):
        # Keep the actual intake worker deterministic; _enqueue_intake still
        # performs the production queue and total-count update.
        with runtime.intake_lock:
            runtime.intake_active.add(chat_id)
            for item in items:
                bridge._enqueue_intake(item, state)
        bridge._intake_worker(chat_id, state)

    with ExitStack() as stack:
        stack.enter_context(Replace(bridge, tg_call=tg_call,
            download_telegram_file=lambda _chat, file_id, **_kw: "/tmp/" + file_id,
            route_prompt=lambda _chat, prompt, _state, **_kw: prompts.append(prompt),
            handle_onboarding=lambda *_a: False,
            handle_whitelist_message=lambda *_a: False,
            handle_persona_reply=lambda *_a: False,
            tenant_isolated=lambda *_a: False))
        stack.enter_context(Replace(bridge.people,
            is_allowed=lambda *_a: True, is_rejected=lambda *_a: False,
            set_profile=lambda *_a: None))
        stack.enter_context(Replace(chat_process, tg_call=tg_call,
            title_reminder_for_next_turn=lambda *_a: False,
            record_title_turn=lambda *_a: None))
        try:
            enqueue_all([message(chat_id, str(i)) for i in range(3)])
            sends = [p for method, p in calls if method == "sendMessage"]
            edits = [p for method, p in calls if method == "editMessageText"]
            assert len(sends) == 1, calls
            assert sends[0]["text"] == "📥 Загружаю вложение (0/3)…"
            assert edits[-1]["text"] == "📥 Загружаю вложение (3/3)…"
            assert all(p["message_id"] == 101 for p in edits)
            assert len(prompts) == 3
            assert runtime.pending_progress_msg_ids[chat_id] == 101

            # Throttled updates do not edit inside one second; a new arrival
            # and the final completion both force an edit.
            before = len(calls)
            bridge._update_download_status(chat_id)
            assert len(calls) == before
            with runtime.pending_progress_lock:
                runtime.attachment_statuses[chat_id]["last_edit"] -= 1.1
            bridge._update_download_status(chat_id)
            assert len(calls) == before + 1
            with runtime.intake_lock:
                runtime.intake_active.add(chat_id)
                bridge._enqueue_intake(message(chat_id, "four"), state)
            assert arrival_edit.wait(2), calls
            assert calls[-1][1]["text"] == "📥 Загружаю вложение (3/4)…"
            bridge._intake_worker(chat_id, state)
            assert calls[-1][1]["text"] == "📥 Загружаю вложение (4/4)…"

            # A warm process already has its next accumulator. It adopts the
            # bubble when this prompt starts a new turn.
            live = record(chat_id)
            with runtime.chat_procs_lock:
                runtime.chat_procs[chat_id] = live
            before_sends = len([1 for method, _ in calls if method == "sendMessage"])
            chat_process.send_turn_to_chat_process(chat_id, "new turn", state)
            assert live["ts"]["progress_msg_id"] == 101
            chat_process._flush_draft(chat_id, live["ts"], force=True)
            assert calls[-1][0] == "editMessageText" and calls[-1][1]["message_id"] == 101
            assert len([1 for method, _ in calls if method == "sendMessage"]) == before_sends
            assert chat_id not in runtime.pending_progress_msg_ids
            assert chat_id not in runtime.attachment_statuses
            with runtime.chat_procs_lock:
                runtime.chat_procs.pop(chat_id, None)

            # The next burst starts a new bubble, even immediately after the
            # previous one was adopted.
            calls.clear()
            enqueue_all([message(chat_id, "next")])
            assert calls[0][0] == "sendMessage"
            assert all("/" not in p["text"] for _, p in calls)
            assert runtime.pending_progress_msg_ids[chat_id] == 102
            with Replace(chat_process.subprocess, Popen=lambda *_a, **_kw: FakeProc()), \
                    Replace(chat_process.threading, Thread=FakeThread):
                chat_process.send_turn_to_chat_process(
                    chat_id, "fresh turn", state, workspace=TMP, config_dir=TMP,
                )
            fresh = runtime.chat_procs[chat_id]
            assert fresh["ts"]["progress_msg_id"] == 102
            chat_process._flush_draft(chat_id, fresh["ts"], force=True)
            assert calls[-1][0] == "editMessageText" and calls[-1][1]["message_id"] == 102
            assert len([1 for method, _ in calls if method == "sendMessage"]) == 1

            # An attachment entering an active turn is finalized in place.
            calls.clear()
            enqueue_all([message(chat_id, "injected")])
            active = record(chat_id, active=True)
            with Replace(chat_process, _ensure_chat_process=lambda *_a, **_kw: active):
                chat_process.send_turn_to_chat_process(chat_id, "injection", state)
            assert calls[-1] == ("editMessageText", {
                "chat_id": chat_id, "message_id": 103,
                "text": STRINGS["ru"]["chat_process_attachment_merged"],
            })
            assert active["ts"]["progress_msg_id"] is None
            assert chat_id not in runtime.pending_progress_msg_ids

            # Queue a second file while the first download is still blocked.
            # Its arrival must refresh the known total on the same bubble.
            other_chat = "1000000003"
            started, release = threading.Event(), threading.Event()

            def slow_download(_chat, file_id, **_kw):
                if file_id == "slow":
                    started.set()
                    assert release.wait(2)
                return "/tmp/" + file_id

            calls.clear()
            with Replace(bridge, download_telegram_file=slow_download):
                with runtime.intake_lock:
                    bridge._enqueue_intake(message(other_chat, "slow"), state)
                assert started.wait(2)
                with runtime.intake_lock:
                    bridge._enqueue_intake(message(other_chat, "later"), state)
                deadline = time.monotonic() + 2
                while not any(p.get("text") == "📥 Загружаю вложение (0/2)…"
                              for method, p in calls if method == "editMessageText"):
                    assert time.monotonic() < deadline, calls
                    time.sleep(0.01)
                release.set()
                while other_chat in runtime.intake_active:
                    assert time.monotonic() < deadline, calls
                    time.sleep(0.01)
            other_calls = [p for method, p in calls if p.get("chat_id") == other_chat]
            assert len([p for p in other_calls if "message_id" not in p]) == 1
            assert other_calls[-1]["text"] == "📥 Загружаю вложение (2/2)…"
            assert chat_process._take_attachment_progress_message(other_chat, other_chat) == 104

            calls.clear()
            enqueue_all([message(chat_id)])
            assert calls == []
            assert chat_id not in runtime.attachment_statuses

            with Replace(bridge, LOCAL_BOT_API=False):
                enqueue_all([message(chat_id, "cloud")])
            assert calls == []
            assert chat_id not in runtime.attachment_statuses
        finally:
            if release is not None:
                release.set()
            with runtime.chat_procs_lock:
                runtime.chat_procs.pop(chat_id, None)
            with runtime.pending_progress_lock:
                runtime.pending_progress_msg_ids.pop(chat_id, None)
                runtime.attachment_statuses.pop(chat_id, None)
                runtime.pending_progress_msg_ids.pop("1000000003", None)
                runtime.attachment_statuses.pop("1000000003", None)
            with runtime.intake_lock:
                runtime.intake_queues.pop(chat_id, None)
                runtime.intake_active.discard(chat_id)


def test_orphaned_batches():
    state = {"1000000001": {"language": "ru"}}
    calls, prompts = [], []
    next_id = [200]
    now = [1000.0]
    empty_chat, cancel_chat, burst_chat, preserve_chat = (
        '1000000010', '1000000011', '1000000012', '1000000013'
    )
    original_build_prompt = bridge._build_message_prompt

    def fake_tg_call(method, params):
        calls.append((method, dict(params)))
        if method == 'sendMessage':
            next_id[0] += 1
            return {'ok': True, 'result': {'message_id': next_id[0]}}
        return {'ok': True}

    def enqueue(chat_id, msg):
        with runtime.intake_lock:
            runtime.intake_active.add(chat_id)
            bridge._enqueue_intake(msg, state)
        bridge._intake_worker(chat_id, state)

    with ExitStack() as stack:
        stack.enter_context(Replace(bridge.speech, transcribe_audio=lambda *_a, **_kw: ''))
        stack.enter_context(Replace(bridge, tg_call=fake_tg_call,
            download_telegram_file=lambda _chat, file_id, **_kw: '/tmp/' + file_id,
            transcribe_voice=lambda *_a, **_kw: '',
            voice_transcription_available=lambda: True,
            _build_message_prompt=lambda msg, *args: '' if msg.get('voice') else original_build_prompt(msg, *args),
            send_message=lambda *_a, **_kw: {'ok': True},
            route_prompt=lambda _chat, prompt, _state, **_kw: prompts.append(prompt),
            handle_onboarding=lambda *_a: False,
            handle_whitelist_message=lambda *_a: False,
            handle_persona_reply=lambda *_a: False,
            tenant_isolated=lambda *_a: False))
        stack.enter_context(Replace(bridge.people,
            is_allowed=lambda *_a: True, is_rejected=lambda *_a: False,
            set_profile=lambda *_a: None))
        stack.enter_context(Replace(chat_process, tg_call=fake_tg_call))
        stack.enter_context(Replace(bridge.threading, Thread=InlineThread))
        stack.enter_context(Replace(chat_process.time, monotonic=lambda: now[0]))
        try:
            # An untranscribed voice with no caption produces no turn.
            voice = {'chat': {'id': empty_chat}, 'from': {'id': '1000000001'},
                     'voice': {'file_id': 'unheard'}}
            enqueue(empty_chat, voice)
            assert prompts == []
            assert calls[-1] == ('deleteMessage', {'chat_id': empty_chat, 'message_id': 201})
            assert empty_chat not in runtime.attachment_statuses
            assert empty_chat not in runtime.pending_progress_msg_ids
            enqueue(empty_chat, message(empty_chat, 'after-empty'))
            assert [p['message_id'] for method, p in calls if method == 'deleteMessage'] == [201]
            assert [p['text'] for method, p in calls if method == 'sendMessage'][-1] == STRINGS['ru']['attachment_loading']
            assert runtime.attachment_statuses[empty_chat]['total'] == 1
            assert runtime.attachment_statuses[empty_chat]['done'] == 1
            assert runtime.attachment_statuses[empty_chat]['status_msg_id'] == 202

            # Canceling the debounce leaves no turn to adopt the bubble.
            enqueue(cancel_chat, message(cancel_chat, 'pending'))
            runtime.pending_batches[cancel_chat] = ['pending prompt']
            handlers.cancel_pending_batch(cancel_chat)
            assert cancel_chat not in runtime.pending_batches
            assert cancel_chat not in runtime.attachment_statuses
            assert cancel_chat not in runtime.pending_progress_msg_ids
            assert ('deleteMessage', {'chat_id': cancel_chat, 'message_id': 203}) in calls
            enqueue(cancel_chat, message(cancel_chat, 'after-cancel'))
            assert runtime.attachment_statuses[cancel_chat]['status_msg_id'] == 204
            assert runtime.attachment_statuses[cancel_chat]['total'] == 1
            assert runtime.attachment_statuses[cancel_chat]['done'] == 1

            # /stop uses the same cancellation path before acknowledging it.
            runtime.pending_batches[cancel_chat] = ['another pending prompt']
            with Replace(bridge, send_message=lambda *_a, **_kw: {'ok': True}):
                bridge._handle_urgent_stop(cancel_chat, state)
            assert cancel_chat not in runtime.pending_batches
            assert cancel_chat not in runtime.attachment_statuses
            assert ('deleteMessage', {'chat_id': cancel_chat, 'message_id': 204}) in calls

            # A 1–2 second gap remains one batch; 15+ seconds opens a new one.
            enqueue(burst_chat, message(burst_chat, 'first'))
            first_id = runtime.attachment_statuses[burst_chat]['status_msg_id']
            now[0] += 1.7
            enqueue(burst_chat, message(burst_chat, 'second'))
            assert runtime.attachment_statuses[burst_chat]['status_msg_id'] == first_id
            assert runtime.attachment_statuses[burst_chat]['total'] == 2
            assert runtime.attachment_statuses[burst_chat]['done'] == 2
            assert any(method == 'editMessageText' and p.get('message_id') == first_id
                       and p.get('text') == '📥 Загружаю вложение (2/2)…'
                       for method, p in calls)
            assert not any(method == 'deleteMessage' and p.get('message_id') == first_id
                           for method, p in calls)
            now[0] += 15.1
            enqueue(burst_chat, message(burst_chat, 'after-idle'))
            assert ('deleteMessage', {'chat_id': burst_chat, 'message_id': first_id}) in calls
            assert runtime.attachment_statuses[burst_chat]['status_msg_id'] != first_id
            assert runtime.attachment_statuses[burst_chat]['total'] == 1
            assert runtime.attachment_statuses[burst_chat]['done'] == 1
            assert runtime.pending_progress_msg_ids[burst_chat] == runtime.attachment_statuses[burst_chat]['status_msg_id']

            # An empty attachment after a valid one must keep the bubble
            # while the earlier prompt is waiting for its turn.
            enqueue(preserve_chat, message(preserve_chat, 'valid'))
            preserved_id = runtime.attachment_statuses[preserve_chat]['status_msg_id']
            runtime.pending_batches[preserve_chat] = ['valid prompt']
            enqueue(preserve_chat, {
                'chat': {'id': preserve_chat}, 'from': {'id': '1000000001'},
                'voice': {'file_id': 'unheard'},
            })
            assert runtime.attachment_statuses[preserve_chat]['status_msg_id'] == preserved_id
            assert runtime.attachment_statuses[preserve_chat]['total'] == 2
            assert runtime.attachment_statuses[preserve_chat]['done'] == 2
            assert not any(method == 'deleteMessage' and p.get('message_id') == preserved_id
                           for method, p in calls)
            handlers.cancel_pending_batch(preserve_chat)
            assert ('deleteMessage', {'chat_id': preserve_chat, 'message_id': preserved_id}) in calls
        finally:
            for chat_id in (empty_chat, cancel_chat, burst_chat, preserve_chat):
                with runtime.pending_progress_lock:
                    runtime.attachment_statuses.pop(chat_id, None)
                    runtime.pending_progress_msg_ids.pop(chat_id, None)
                with runtime.intake_lock:
                    runtime.intake_queues.pop(chat_id, None)
                    runtime.intake_active.discard(chat_id)
                runtime.pending_batches.pop(chat_id, None)


if __name__ == "__main__":
    main()
    test_orphaned_batches()
    print("CLOSED: attachment bursts reuse one status bubble and hand it to the correct turn.")
