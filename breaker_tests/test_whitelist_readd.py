"""A removed person keeps the same tenant when access is granted again."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
OWNER = "1000000001"
PERSON = "1000000002"


def main():
    with tempfile.TemporaryDirectory() as scratch:
        os.environ.update(TELEGRAM_BOT_TOKEN="000000:test", OWNER_ID=OWNER,
                          BRIDGE_STATE_FILE=str(Path(scratch) / "state.json"),
                          BRIDGE_PEOPLE_FILE=str(Path(scratch) / "people.json"),
                          BRIDGE_ISOLATION="off", BRIDGE_ISOLATED_MCP_DIR=str(Path(scratch) / "no-mcp"))
        sys.path.insert(0, str(ROOT))
        import people
        import handlers
        from strings import STRINGS, current_language

        current_language.set("ru")
        events = []
        response = None

        def fake_unlock(argv, **kwargs):
            events.append(("unlock", list(argv)))
            assert argv == ["sudo", "-n", "/usr/local/sbin/tenant-provision", "unlock", PERSON]
            assert kwargs["timeout"] == 120
            return response

        def fake_ensure(value, kind):
            events.append(("ensure", value, kind))
            return {"id": value, "uid": 20001, "home": "/tenant/existing"}

        def fake_admin(value):
            events.append(("admin", value))
            return True, "ok"

        missing = subprocess.CompletedProcess([], 2, "", f"tenant-provision: user t{PERSON} does not exist")
        restored = subprocess.CompletedProcess([], 0, json.dumps(
            {"id": PERSON, "kind": "main", "user": f"t{PERSON}", "unlocked": True, "was_locked": True}), "")
        active = subprocess.CompletedProcess([], 0, json.dumps(
            {"id": PERSON, "kind": "main", "user": f"t{PERSON}", "unlocked": True, "was_locked": False}), "")
        error = subprocess.CompletedProcess([], 2, "", "tenant-provision: unsafe tenant")

        with patch.object(handlers.subprocess, "run", side_effect=fake_unlock), \
                patch.object(handlers, "ensure_tenant", side_effect=fake_ensure), \
                patch.object(handlers, "tg_call", return_value={"ok": True}), \
                patch.object(people, "admins", return_value=set()), \
                patch.object(people, "grant_admin", side_effect=fake_admin):
            response = missing
            text = handlers._wl_finish_add(PERSON, False)
            assert STRINGS["ru"]["wl_tenant_created"] in text, text
            assert [event[0] for event in events] == ["unlock", "ensure"]
            assert people.is_allowed(PERSON)

            people.remove(PERSON)
            events.clear()
            response = restored
            text = handlers._wl_finish_add(PERSON, False)
            assert STRINGS["ru"]["wl_tenant_restored"] in text, text
            assert [event[0] for event in events] == ["unlock", "ensure"]
            assert people.is_allowed(PERSON)

            events.clear()
            text = handlers._wl_finish_add(PERSON, False)
            assert text == STRINGS["ru"]["wl_already"] and not events

            people.remove(PERSON)
            events.clear()
            response = error
            text = handlers._wl_finish_add(PERSON, False)
            assert "unsafe tenant" in text and STRINGS["ru"]["wl_tenant_failed"].split(":")[0] in text
            assert [event[0] for event in events] == ["unlock"]

            people.remove(PERSON)
            events.clear()
            response = restored
            text = handlers._wl_finish_add(PERSON, True)
            assert STRINGS["ru"]["wl_tenant_restored"] in text
            assert [event[0] for event in events] == ["admin", "unlock", "ensure"]

            people.remove(PERSON)
            events.clear()
            response = active
            text = handlers._wl_finish_add(PERSON, False)
            assert STRINGS["ru"]["wl_tenant_created"] in text


if __name__ == "__main__":
    main()
