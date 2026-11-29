"""The string catalog formats exactly, falls back to en, and fails loudly.

Run directly with:
    python3 breaker_tests/test_strings.py
"""

import os
from collections import Counter
import re
from string import Formatter
import sys


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from strings import COMMAND_DESCRIPTIONS, STRINGS, _WL_STRINGS, t  # noqa: E402


ALLOWED_IDENTICAL = {
    "uk": {
        # These are the same natural Ukrainian and Russian words in this UI.
        "handlers_handle_command_19", "handlers_handle_command_37",
        "chat_process_chat_reader_loop_7", "chat_process_flush_draft_1",
        "wl_list", "wl_back",
        # These are fixed role names shown and stored as member/admin.
        "wl_member", "wl_admin",
    },
    "kk": {
        # These are fixed role names shown and stored as member/admin.
        "wl_member", "wl_admin",
    },
    "de": {
        # Status is also the German word; Member/Admin are fixed role names.
        "handlers_handle_command_34", "wl_member", "wl_admin",
    },
}


def main():
    assert t("handlers_handle_persona_reply_2", lang="ru", value0="таймаут") == \
        "Не удалось прочитать файл персоны: таймаут"
    assert t("handlers_handle_command_17", lang="ru", value0="model-x", value1="Список") == \
        "Модель «model-x» недоступна.\n\nСписок"

    try:
        t("missing_catalog_key")
    except KeyError:
        pass
    else:
        raise AssertionError("t() must raise KeyError for a key missing even from ru")

    assert t("handlers_handle_command_4", lang="xx") == STRINGS["en"]["handlers_handle_command_4"]
    source = STRINGS["ru"]
    formatter = Formatter()
    assert set(COMMAND_DESCRIPTIONS) == set(STRINGS)
    assert set(_WL_STRINGS) == set(STRINGS)
    assert all(set(texts) == set(_WL_STRINGS["ru"]) for texts in _WL_STRINGS.values())
    for language, translated in STRINGS.items():
        assert set(translated) == set(source), language
        assert set(COMMAND_DESCRIPTIONS[language]) == set(COMMAND_DESCRIPTIONS["ru"])
        assert all(1 <= len(description) <= 256 for description in COMMAND_DESCRIPTIONS[language].values())
        for command, description in COMMAND_DESCRIPTIONS[language].items():
            if language in ("en", "de"):
                assert not re.search(r"[\u0400-\u04ff]", description), (language, command)
            if language in ("uk", "kk"):
                assert description != COMMAND_DESCRIPTIONS["ru"][command], (language, command)
            if language == "de":
                assert description != COMMAND_DESCRIPTIONS["en"][command], (language, command)
        for key, original in source.items():
            fields = Counter(field for _, field, _, _ in formatter.parse(original) if field)
            translated_fields = Counter(field for _, field, _, _ in formatter.parse(translated[key]) if field)
            assert fields == translated_fields, (language, key)
            assert original.count("```") == translated[key].count("```"), (language, key)
            assert original.count("`") == translated[key].count("`"), (language, key)
            assert original.count("<details>") == translated[key].count("<details>"), (language, key)
            if language in ("en", "de"):
                assert not re.search(r"[\u0400-\u04ff]", translated[key]), (language, key)
            if language in ("uk", "kk") and key not in ALLOWED_IDENTICAL[language]:
                assert translated[key] != original, (language, key)
            if language == "de" and key not in ALLOWED_IDENTICAL["de"]:
                assert translated[key] != STRINGS["en"][key], (language, key)
            if key in _WL_STRINGS["ru"]:
                assert translated[key] == _WL_STRINGS[language][key], (language, key)
    for language, keys in ALLOWED_IDENTICAL.items():
        reference = STRINGS["en"] if language == "de" else source
        assert all(STRINGS[language][key] == reference[key] for key in keys), language


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"STILL BROKEN: {exc}")
        raise SystemExit(1)
    else:
        print("CLOSED: string catalog formats correctly, falls back to ru, and fails loudly on a missing key.")
        raise SystemExit(0)
