"""Hermetic checks for the optional relay-owned delegation exchange."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
with tempfile.TemporaryDirectory(prefix="bridge_delegate_import_") as import_dir:
    os.environ.update(TELEGRAM_BOT_TOKEN="000000:test", OWNER_ID="1",
                      BRIDGE_STATE_FILE=str(Path(import_dir) / "state.json"),
                      BRIDGE_ISOLATION="off", BRIDGE_DELEGATE_DIR="")
    import bridge  # noqa: E402


class StopLoop(Exception):
    pass


class SharedDelegateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge_delegate_test_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.shared = self.root / "shared"
        self.legacy_queue = self.root / "legacy_queue"
        self.legacy_result = self.root / "legacy_result"
        self.external = self.root / "external"
        self.external.mkdir()
        self.copiers = []
        for name, value in (("CROSS_DELEGATE_QUEUE_DIR", self.legacy_queue),
                            ("CROSS_DELEGATE_RESULT_DIR", self.legacy_result),
                            ("EXTERNAL_RESULT_DIR", self.external)):
            patcher = patch.object(bridge, name, str(value))
            patcher.start()
            self.addCleanup(patcher.stop)

    def shared_dirs(self):
        for part in ("queue", "result", "final"):
            (self.shared / part).mkdir(parents=True, exist_ok=True)

    def request(self, body, directory=None):
        request_id = uuid.uuid4().hex
        path = (directory or self.shared / "queue") / f"{request_id}.json"
        path.write_bytes(json.dumps(body).encode())
        return request_id, path

    def run_one(self, delegate_dir, accepted=True):
        class CapturedThread:
            def __init__(inner, target, args, daemon):
                self.copiers.append((target, args))

            def start(inner):
                pass

        with patch.object(bridge, "BRIDGE_DELEGATE_DIR", delegate_dir), \
             patch.object(bridge, "default_language", return_value="en"), \
             patch.object(bridge, "_set_chat_language"), \
             patch.object(bridge.people, "is_allowed", return_value=True), \
             patch.object(bridge, "_account_status_or_report", return_value="ready"), \
             patch.object(bridge, "start_delegate_turn", return_value=accepted) as start, \
             patch.object(bridge.threading, "Thread", CapturedThread), \
             patch.object(bridge.time, "sleep", side_effect=[None, StopLoop()]):
            with self.assertRaises(StopLoop):
                bridge._cross_delegate_watcher_loop({})
        return start

    def test_unset_keeps_legacy_paths_and_mode(self):
        self.legacy_queue.mkdir()
        request_id, _ = self.request({"chat_id": 2, "text": "task"}, self.legacy_queue)
        start = self.run_one("")
        self.assertEqual(start.call_count, 1)
        result_path = self.legacy_result / f"{request_id}.json"
        result = json.loads(result_path.read_text())
        self.assertEqual(result["final"]["path"], str(self.external / f"{request_id}.json"))
        self.assertEqual(stat.S_IMODE(result_path.stat().st_mode), 0o600)
        self.assertFalse(self.shared.exists())
        self.assertEqual(self.copiers, [])

    def test_shared_acceptance_and_final_copy_after_timestamp(self):
        self.shared_dirs()
        request_id, _ = self.request({"chat_id": 2, "text": "task"})
        start = self.run_one(str(self.shared))
        self.assertEqual(start.call_count, 1)
        result_path = self.shared / "result" / f"{request_id}.json"
        result = json.loads(result_path.read_text())
        self.assertTrue(result["done"] and result["ok"])
        self.assertEqual(stat.S_IMODE(result_path.stat().st_mode), 0o660)
        final_path = self.shared / "final" / f"{request_id}.json"
        self.assertEqual(result["final"]["path"], str(final_path))
        self.assertTrue(result["final"]["consume"])
        self.assertEqual(list(self.legacy_result.iterdir()), [])
        self.assertEqual(len(self.copiers), 1)
        source = self.external / f"{request_id}.json"
        source.write_text(json.dumps({"ts": result["final"]["after_ts"] - 1,
                                      "text": "old", "ok": True}))
        target, args = self.copiers[0]
        worker = threading.Thread(target=target, args=args, daemon=True)
        worker.start()
        time.sleep(0.1)
        self.assertFalse(final_path.exists())
        payload = {"ts": result["final"]["after_ts"] + 1, "text": "answer", "ok": True}
        replacement = self.external / "replacement.tmp"
        replacement.write_text(json.dumps(payload))
        os.replace(replacement, source)
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(json.loads(final_path.read_text()), payload)
        self.assertEqual(stat.S_IMODE(final_path.stat().st_mode), 0o660)
        self.assertFalse(source.exists())

    def test_legacy_queue_is_still_served_when_shared_is_set(self):
        self.shared_dirs()
        self.legacy_queue.mkdir()
        request_id, _ = self.request({"chat_id": 2, "text": "peer"}, self.legacy_queue)
        start = self.run_one(str(self.shared))
        self.assertEqual(start.call_count, 1)
        result_path = self.legacy_result / f"{request_id}.json"
        result = json.loads(result_path.read_text())
        self.assertEqual(result["final"]["path"], str(self.external / f"{request_id}.json"))
        self.assertEqual(stat.S_IMODE(result_path.stat().st_mode), 0o600)
        self.assertEqual(list((self.shared / "result").iterdir()), [])
        self.assertEqual(self.copiers, [])

    def test_refusal_does_not_start_copy(self):
        self.shared_dirs()
        request_id, _ = self.request({"chat_id": 2, "text": "task"})
        source = self.external / f"{request_id}.json"
        source.write_text('{"ts": 1, "text": "refused", "ok": false}')
        self.run_one(str(self.shared), accepted=False)
        result = json.loads((self.shared / "result" / f"{request_id}.json").read_text())
        self.assertFalse(result["ok"])
        self.assertNotIn("final", result)
        self.assertEqual(self.copiers, [])
        self.assertFalse(source.exists())
        self.assertFalse((self.shared / "final" / f"{request_id}.json").exists())

    def test_unsafe_requests_are_rejected(self):
        self.shared_dirs()
        target = self.root / "target.json"
        target.write_text('{"chat_id": 2, "text": "task"}')
        paths = []
        link = self.shared / "queue" / f"{uuid.uuid4().hex}.json"
        link.symlink_to(target)
        paths.append(link)
        fifo = self.shared / "queue" / f"{uuid.uuid4().hex}.json"
        os.mkfifo(fifo)
        paths.append(fifo)
        large = self.shared / "queue" / f"{uuid.uuid4().hex}.json"
        large.write_bytes(b" " * (256 * 1024 + 1))
        paths.append(large)
        start = self.run_one(str(self.shared))
        self.assertEqual(start.call_count, 0)
        for path in paths:
            self.assertFalse(path.exists())
            result = json.loads((self.shared / "result" / path.name).read_text())
            self.assertFalse(result["ok"])
        self.assertTrue(target.exists())

    def test_broken_json_is_rejected_as_before(self):
        self.shared_dirs()
        request_id = uuid.uuid4().hex
        path = self.shared / "queue" / f"{request_id}.json"
        path.write_text("{broken")
        start = self.run_one(str(self.shared))
        self.assertEqual(start.call_count, 0)
        self.assertFalse(path.exists())
        result = json.loads((self.shared / "result" / path.name).read_text())
        self.assertFalse(result["ok"])
        self.assertNotIn("final", result)

    def test_cleanup_only_old_regular_uuid_files(self):
        self.shared_dirs()
        old = time.time() - 3700
        for part in ("result", "final"):
            directory = self.shared / part
            stale = directory / f"{uuid.uuid4().hex}.json"
            stale.write_text("old")
            os.utime(stale, (old, old))
            fresh = directory / f"{uuid.uuid4().hex}.json"
            fresh.write_text("new")
            named = directory / "other.json"
            named.write_text("other")
            os.utime(named, (old, old))
            link = directory / f"{uuid.uuid4().hex}.json"
            link.symlink_to(named)
            bridge._clean_shared_delegate_results(str(self.shared), time.time())
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(named.exists())
            self.assertTrue(link.is_symlink())

    def test_missing_shared_directories_are_not_created(self):
        self.run_one(str(self.shared))
        self.assertFalse(self.shared.exists())


if __name__ == "__main__":
    unittest.main()
