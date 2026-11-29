"""Default language follows the owner until a chat chooses its own language."""

import os
import contextvars
from pathlib import Path
import sys
import tempfile


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main():
    with tempfile.TemporaryDirectory(prefix="breaker_default_language_") as temporary:
        os.environ["HOME"] = temporary
        os.environ["OWNER_ID"] = "1000000001"
        os.environ["BRIDGE_STATE_FILE"] = str(Path(temporary) / "state.json")
        os.environ["BRIDGE_PEOPLE_FILE"] = str(Path(temporary) / "people.json")
        os.environ["TELEGRAM_BOT_TOKEN"] = "000000:test"

        import handlers
        import runtime
        from state_store import _chat_state, _set_chat_language, default_language, get_language
        from strings import STRINGS, current_language, t

        owner = str(runtime.OWNER_ID)
        person = "2000000002"
        state = {owner: {"language": "uk"}}
        assert default_language(state) == "uk"
        assert get_language(state, person) == "uk"
        assert _chat_state(state, person) == {}
        assert "language" not in state[person]
        _set_chat_language(state, person)
        assert current_language.get() == "uk"

        state[owner]["language"] = "de"
        assert get_language(state, person) == "de"
        state[person]["language"] = "kk"
        assert get_language(state, person) == "kk"
        state[owner]["language"] = "en"
        assert get_language(state, person) == "kk"
        del state[owner]["language"]
        assert get_language(state, "3000000003") == "en"
        state[owner]["language"] = "xx"
        assert default_language(state) == "en"
        assert get_language(state, "3000000003") == "en"

        calls = []
        handlers.tg_call = lambda method, payload: calls.append((method, payload)) or {"ok": True}
        handlers.register_commands(state)
        base = [payload for method, payload in calls if method == "setMyCommands"
                and "language_code" not in payload and "scope" not in payload]
        assert base[-1]["commands"][0]["description"] == handlers.COMMAND_DESCRIPTIONS["en"]["language"]

        handlers._persona_is_default = lambda chat_id: True
        handlers._seed_default_persona = lambda chat_id, language: None
        handlers.send_message = lambda chat_id, message: {"ok": True, "result": {"message_id": 1}}
        handlers.edit_message = lambda chat_id, message_id, message: {"ok": True}
        assert handlers.handle_command(person, "/language uk", state)
        assert state[person]["language"] == "uk"
        state[owner]["language"] = "de"
        assert get_language(state, person) == "uk"

        assert contextvars.Context().run(current_language.get) == "en"
        assert contextvars.Context().run(t, "runtime_module_1") == STRINGS["en"]["runtime_module_1"]
        assert not hasattr(runtime, "DRAINING_TEXT")
        assert t("runtime_module_1", lang="xx") == STRINGS["en"]["runtime_module_1"]


if __name__ == "__main__":
    main()
    print("default language: OK")
