"""Hermetic coverage for session-title, turn reminders, and session footers."""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="bridge_session_titles_"))
os.environ.update(TELEGRAM_BOT_TOKEN="fake", OWNER_ID="1000000001",
                  BRIDGE_STATE_FILE=str(TMP / "state.json"),
                  BRIDGE_PEOPLE_FILE=str(TMP / "people.json"),
                  BRIDGE_TENANT_CONTROL_DIR=str(TMP / "control"),
                  BRIDGE_ISOLATED_MCP_DIR=str(TMP / "no-mcp"),
                  BRIDGE_ISOLATION="off")
sys.path.insert(0, str(ROOT))
import chat_process  # noqa: E402
import runtime  # noqa: E402
import state_store  # noqa: E402


SID = "e5b211d6-1122-4333-8444-abcdef123456"
SID2 = "a1b2c3d4-1122-4333-8444-abcdef123456"


def test_tool():
    home = TMP / "home"
    cwd = home / "workspace" / "a.b"
    cwd.mkdir(parents=True)
    config = home / ".claude-bridge"
    project = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    project.mkdir(parents=True)
    path = project / f"{SID}.jsonl"
    initial = json.dumps({"type": "user", "message": {"content": "Почини экспорт PDF"}}, ensure_ascii=False) + "\n"
    path.write_text(initial, encoding="utf-8")
    env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(config), "CLAUDE_CODE_SESSION_ID": SID}
    tool = str(ROOT / "isolation/tools/session-title")

    def run(title, *, place=cwd, extra=()):
        return subprocess.run([sys.executable, tool, title, *extra], cwd=place, env=env,
                              capture_output=True, text=True)

    result = run("  Экспорт   PDF   сломан  ")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"ok": True, "title": "Экспорт PDF сломан"}
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert len(lines) == 2 and lines[0] == initial and lines[1].endswith("\n")
    assert json.loads(lines[1]) == {"type": "ai-title", "aiTitle": "Экспорт PDF сломан", "sessionId": SID}
    assert run("Новая тема", extra=("--session", SID)).returncode == 0
    assert state_store.session_digest(path.read_text(encoding="utf-8").splitlines())[0] == "Новая тема"
    listing = subprocess.run([sys.executable, str(ROOT / "isolation/tools/list-sessions")],
                             cwd=cwd, env=env, capture_output=True, text=True, check=True)
    assert json.loads(listing.stdout)["sessions"][0]["preview"] == "Новая тема"
    assert state_store.session_digest([json.dumps({"type": "custom-title", "customTitle": "Ручное имя"}),
                                       *path.read_text(encoding="utf-8").splitlines()])[0] == "Ручное имя"

    before = path.read_bytes()
    for bad in ("", "  ", "x" * 81, "сбой\nимя", "сбой\tимя", "x\x1fy"):
        result = run(bad)
        assert result.returncode == 2 and result.stderr, (bad, result)
    for bad_sid in ("../other", "broken", SID2):
        result = run("Тема", extra=("--session", bad_sid))
        assert result.returncode == 2 and result.stderr, bad_sid
    # a shell that changed directory since the session started still finds its session
    deeper = cwd / "sub"
    deeper.mkdir()
    assert run("Из подкаталога", place=deeper).returncode == 0
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["aiTitle"] == "Из подкаталога"
    before = path.read_bytes()
    link = project / f"{SID2}.jsonl"
    link.symlink_to(path)
    assert run("Тема", extra=("--session", SID2)).returncode == 2
    link.unlink()
    assert path.read_bytes() == before


class FakeProcess:
    def __init__(self):
        self.stdin = io.StringIO()
        self.stdout = []
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0


class FakeThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


def test_turn_prompts():
    chat = "1000000002"
    state = {}
    launches = []

    def popen(argv, **kwargs):
        prompt_path = Path(argv[argv.index("--append-system-prompt-file") + 1])
        launches.append((list(argv), prompt_path.read_text(encoding="utf-8"), prompt_path))
        return FakeProcess()

    def sent(number_label):
        message = json.loads(chat_process.chat_procs[chat]["proc"].stdin.getvalue().splitlines()[-1])
        blocks = message["message"]["content"]
        assert blocks[0]["text"] == number_label  # the user's text is never touched
        return blocks

    with patch.object(chat_process.subprocess, "Popen", side_effect=popen), \
            patch.object(chat_process.threading, "Thread", FakeThread):
        for number in range(1, 12):
            prompt = f"Пользовательский ход {number}"
            chat_process.send_turn_to_chat_process(chat, prompt, state, workspace=str(TMP),
                                                    config_dir=str(TMP / "config"))
            blocks = sent(prompt)
            if number == 1:
                state_store.set_session(state, chat, SID, adopt_new=True)
            # the reminder is a separate sentinel block on turns 2 and 10 only
            assert (runtime.SESSION_TITLE_NOTE in [b["text"] for b in blocks]) == (number in (2, 10))
            assert (runtime.MID_TURN_NOTE in [b["text"] for b in blocks]) == (number > 1)
            if number in (2, 10):
                assert blocks[1]["text"] == runtime.SESSION_TITLE_NOTE
        # a stable system prompt: one process start, never restarted for the reminder
        assert len(launches) == 1, len(launches)
        assert all(runtime.SESSION_TITLE_REMINDER not in prompt_text for _, prompt_text, _ in launches)
        argv, system_prompt, prompt_path = launches[0]
        assert prompt_path.is_relative_to(TMP / "control")
        assert system_prompt.count(runtime.SESSION_TITLE_MARKER) == 1
        state_store.set_session(state, chat, SID2)
        chat_process.send_turn_to_chat_process(chat, "Новая сессия, ход 1", state,
                                                workspace=str(TMP), config_dir=str(TMP / "config"))
        assert runtime.MID_TURN_NOTE in [b["text"] for b in sent("Новая сессия, ход 1")]
        chat_process.send_turn_to_chat_process(chat, "Новая сессия, ход 2", state,
                                                workspace=str(TMP), config_dir=str(TMP / "config"))
        assert runtime.SESSION_TITLE_NOTE in [b["text"] for b in sent("Новая сессия, ход 2")]
    chat_process.chat_procs.pop(chat, None)
    section = runtime.with_session_title_guidance("Custom persona")
    assert runtime.with_session_title_guidance(section).count(runtime.SESSION_TITLE_MARKER) == 1


def test_digest_ignores_reminder():
    note = {"type": "text", "text": runtime.SESSION_TITLE_NOTE}
    lines = [json.dumps(row) for row in (
        {"type": "user", "message": {"content": [{"type": "text", "text": "почини экспорт отчёта в PDF"}, note]}},
        {"type": "last-prompt", "lastPrompt": "а на проде тоже?" + runtime.SESSION_TITLE_NOTE},
    )]
    preview, _ = state_store.session_digest(lines)
    assert "bridge-note" not in preview and "Проверь название" not in preview, preview
    assert preview == "почини экспорт отчёта в PDF \u21b3 а на проде тоже?", preview


def test_footer():
    from strings import current_language
    current_language.set("ru")
    chat = "1000000002"
    state = {"1000000001": {"language": "ru"}}
    ts = {"current_session_id": SID, "last_usage": {"input_tokens": 5, "output_tokens": 2}}
    footer = chat_process._format_turn_footer(state, chat, ts)
    assert footer == "Токены: in: 5, out: 2 · сессия: e5b211d6"
    assert chat_process._format_turn_footer(state, chat, {**ts, "current_session_id": None}) == "Токены: in: 5, out: 2"
    delegated = {**state, chat: {"pending_delegator_session_id": SID2}}
    footer = chat_process._format_turn_footer(delegated, chat, ts)
    assert footer.count("e5b211d6") == 1 and "· сессия:" not in footer


if __name__ == "__main__":
    test_tool()
    test_turn_prompts()
    test_digest_ignores_reminder()
    test_footer()
    print("CLOSED: title tool, prompt cadence, and session footer are correct.")
