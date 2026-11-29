"""Hermetic checks for the tenant login-expiry tool and reminder pass."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000:test")
os.environ.setdefault("OWNER_ID", "1")
import bridge  # noqa: E402


class LoginExpiryToolTests(unittest.TestCase):
    def test_credentials_and_unavailable_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".credentials.json"
            env = {**os.environ, "CLAUDE_CONFIG_DIR": directory}

            def run():
                proc = subprocess.run([sys.executable, str(ROOT / "isolation/tools/login-expiry")],
                                      env=env, capture_output=True, text=True, check=True)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(len(proc.stdout.splitlines()), 1)
                self.assertNotIn("secret-token", proc.stdout)
                return json.loads(proc.stdout)

            self.assertEqual(run(), {"refresh_expires_at": None})
            path.write_text(json.dumps({"claudeAiOauth": {
                "refreshToken": "secret-token", "refreshTokenExpiresAt": 1_800_000_123_456,
                "expiresAt": 1_700_000_000_000,
            }}))
            self.assertEqual(run(), {"refresh_expires_at": 1_800_000_123})
            path.write_text("{broken")
            self.assertEqual(run(), {"refresh_expires_at": None})
            path.write_text("{}")
            self.assertEqual(run(), {"refresh_expires_at": None})


class ReminderTests(unittest.TestCase):
    NOW = 1_800_000_000

    def setUp(self):
        self.state = {"1": {"language": "en", "account_status": "ready"},
                      "2": {"language": "uk", "account_status": "ready"},
                      "3": {"language": "ru", "account_status": "ready"},
                      "4": {"language": "de"}}
        self.records = {"2": {"enabled": True}, "3": {"enabled": True},
                        "4": {"enabled": False}}
        self.expiries = {"1": None, "2": self.NOW + 3600, "3": None}
        self.sent = []
        self.saved = []
        self.checked = []
        self.delivery_ok = True

        def tool(chat_id, kind, command):
            self.assertEqual(command, "login-expiry")
            self.checked.append(chat_id)
            if self.expiries[chat_id] == "error":
                raise RuntimeError("tool error")
            return {"refresh_expires_at": self.expiries[chat_id]}

        def telegram(method, params):
            self.assertEqual(method, "sendMessage")
            self.sent.append(dict(params))
            if str(params["chat_id"]) == "2" and not self.delivery_ok:
                return {"ok": False}
            return {"ok": True}

        def save(state):
            self.saved.append({key: dict(value) for key, value in state.items()})

        self.patches = [
            patch.object(bridge, "OWNER_ID", "1"),
            patch.object(bridge.people, "load", return_value={"people": self.records}),
            patch.object(bridge, "tenant_target", return_value=("main", "bridge")),
            patch.object(bridge, "tenant_tool_json", side_effect=tool),
            patch.object(bridge, "tg_call", side_effect=telegram),
            patch.object(bridge, "_wl_label", side_effect=lambda cid: f"Person (@p{cid})"),
            patch.object(bridge, "save_state", side_effect=save),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def run_pass(self):
        bridge._login_reminder_pass(self.state, now=self.NOW)

    def test_threshold_one_delivery_and_owner_copy_in_owner_language(self):
        self.expiries["2"] = self.NOW + 48 * 3600
        self.run_pass()
        self.assertEqual(self.sent, [])
        self.expiries["2"] -= 1
        self.run_pass()
        self.assertEqual([str(item["chat_id"]) for item in self.sent], ["2", "1"])
        self.assertIn("Вхід у Claude", self.sent[0]["text"])
        self.assertIn("Sign-in reminder sent: Person (@p2)", self.sent[1]["text"])
        self.assertIn("2027-01-17 07:59", self.sent[0]["text"])
        self.assertEqual(self.state["2"]["login_reminded_for"], self.expiries["2"])

    def test_expired_repeated_and_new_login_expiry(self):
        self.expiries["2"] = self.NOW - 1
        self.run_pass()
        self.assertIn("Термін входу", self.sent[0]["text"])
        self.assertIn("already expired", self.sent[1]["text"])
        self.run_pass()
        self.assertEqual(len(self.sent), 2)
        self.expiries["2"] = self.NOW + 100
        self.run_pass()
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.state["2"]["login_reminded_for"], self.NOW + 100)

    def test_expired_with_no_ready_status(self):
        self.expiries["2"] = self.NOW - 1
        for status_present in (True, False):
            with self.subTest(status_present=status_present):
                self.sent.clear()
                self.checked.clear()
                self.state["2"].pop("login_reminded_for", None)
                if status_present:
                    self.state["2"]["account_status"] = None
                else:
                    self.state["2"].pop("account_status", None)
                self.run_pass()
                self.run_pass()
                self.assertEqual([str(item["chat_id"]) for item in self.sent], ["2", "1"])
                self.assertIn("Термін входу", self.sent[0]["text"])
                self.assertIn("already expired", self.sent[1]["text"])
                self.assertEqual(self.state["2"]["login_reminded_for"], self.expiries["2"])
                self.assertEqual(self.checked, ["1", "2", "3", "1", "2", "3"])

    def test_awaiting_code_skips_expiry_check(self):
        self.state["2"]["account_status"] = "awaiting_code"
        self.expiries["2"] = self.NOW - 1
        self.run_pass()
        self.assertEqual(self.checked, ["1", "3"])
        self.assertEqual(self.sent, [])

    def test_no_state_record_skips_expiry_check(self):
        del self.state["2"]
        self.expiries["2"] = self.NOW - 1
        self.run_pass()
        self.assertEqual(self.checked, ["1", "3"])
        self.assertEqual(self.sent, [])
        self.assertNotIn("2", self.state)

    def test_no_credentials_with_state_record_sends_nothing(self):
        self.state["2"]["account_status"] = None
        self.expiries["2"] = None
        self.run_pass()
        self.assertEqual(self.checked, ["1", "2", "3"])
        self.assertEqual(self.sent, [])

    def test_null_unready_disabled_and_tool_error_do_not_block_other_people(self):
        self.state["2"]["account_status"] = "awaiting_code"
        self.expiries["3"] = self.NOW + 300
        self.run_pass()
        self.assertEqual(self.checked, ["1", "3"])
        self.assertEqual([str(item["chat_id"]) for item in self.sent], ["3", "1"])
        self.sent.clear()
        self.checked.clear()
        self.state["2"]["account_status"] = "ready"
        self.expiries["2"] = "error"
        self.run_pass()
        self.assertEqual(self.checked, ["1", "2", "3"])
        self.assertEqual(self.sent, [])
        self.expiries["3"] = self.NOW + 301
        self.run_pass()
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("login_reminded_for", self.state["4"])

    def test_owner_gets_only_own_reminder(self):
        self.expiries["1"] = self.NOW + 120
        self.expiries["2"] = None
        self.run_pass()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(str(self.sent[0]["chat_id"]), "1")
        self.assertIn("Your Claude sign-in", self.sent[0]["text"])

    def test_failed_delivery_marks_owner_and_never_retries(self):
        self.delivery_ok = False
        self.run_pass()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Could not send", self.sent[1]["text"])
        self.run_pass()
        self.assertEqual(len(self.sent), 2)

    def test_state_saved_before_delivery(self):
        original = bridge.tg_call

        def inspect(method, params):
            self.assertTrue(self.saved)
            self.assertEqual(self.saved[-1]["2"]["login_reminded_for"], self.expiries["2"])
            return original(method, params)

        with patch.object(bridge, "tg_call", side_effect=inspect):
            self.run_pass()


if __name__ == "__main__":
    unittest.main()
