"""Hermetic speech and video transcription checks."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
with tempfile.TemporaryDirectory(prefix="speech_test_state_") as state_dir:
    os.environ.update(TELEGRAM_BOT_TOKEN="fake", OWNER_ID="1000000001",
                      BRIDGE_STATE_FILE=str(Path(state_dir) / "state.json"),
                      BRIDGE_ISOLATION="off")
    import speech  # noqa: E402
    import telegram_api  # noqa: E402
    import bridge  # noqa: E402
    from strings import t  # noqa: E402


class Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        return json.dumps(self.value).encode()


def test_audio(folder):
    audio = folder / "sample.ogg"
    audio.write_bytes(b"audio")
    seen = []

    def urlopen(request, timeout):
        seen.append((request, timeout))
        return Response({"candidates": [{"content": {"parts": [{"text": "spoken words"}]}}]})

    with patch.dict(os.environ, {"GEMINI_API_KEY": "SECRET-MARKER", "GEMINI_MODEL": "test-model"}), \
            patch.object(speech.urllib.request, "urlopen", side_effect=urlopen), \
            patch.object(telegram_api, "local_voice_transcription_available", return_value=False):
        assert speech.transcribe_audio(str(audio)) == "spoken words"
        assert telegram_api.voice_transcription_available()
    request, timeout = seen[0]
    body = json.loads(request.data)
    assert request.get_header("X-goog-api-key") == "SECRET-MARKER"
    assert request.full_url.endswith("/test-model:generateContent")
    assert timeout == 60 and body["generationConfig"]["temperature"] == 0
    assert base64.b64decode(body["contents"][0]["parts"][0]["inline_data"]["data"]) == b"audio"

    fallback = []
    with patch.dict(os.environ, {"GEMINI_API_KEY": "SECRET-MARKER"}), \
            patch.object(speech.urllib.request, "urlopen", return_value=Response({"candidates": []})), \
            patch.object(telegram_api, "local_voice_transcription_available", return_value=True), \
            patch.object(telegram_api, "transcribe_voice", side_effect=lambda p, language: fallback.append((p, language)) or "local"):
        assert speech.transcribe_audio(str(audio), "uk") == "local"
    assert fallback == [(str(audio), "uk")]

    with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
            patch.object(speech.urllib.request, "urlopen", side_effect=AssertionError("network")), \
            patch.object(telegram_api, "local_voice_transcription_available", return_value=True), \
            patch.object(telegram_api, "transcribe_voice", return_value="offline"):
        assert speech.transcribe_audio(str(audio)) == "offline"
        assert telegram_api.voice_transcription_available()

    with patch.dict(os.environ, {"GEMINI_API_KEY": "SECRET-MARKER"}), \
            patch.object(speech.urllib.request, "urlopen", side_effect=RuntimeError("SECRET-MARKER")), \
            patch.object(telegram_api, "local_voice_transcription_available", return_value=False):
        result = speech.transcribe_audio(str(audio))
        assert result == "" and "SECRET-MARKER" not in result


def test_video(folder):
    video = folder / "video.mp4"
    video.write_bytes(b"video")
    commands = []
    temp_paths = []

    def ffmpeg(*args):
        commands.append(args)
        output = Path(args[-1])
        temp_paths.append(output.parent)
        if "segment" in args:
            for number in range(3):
                Path(str(output).replace("%03d", f"{number:03d}")).write_bytes(b"chunk")
        else:
            output.write_bytes(b"audio")
        return subprocess.CompletedProcess(args, 0, stderr=b"")

    pieces = iter(["first", RuntimeError("chunk failed"), "third"])

    def transcribe_piece(*_args, **_kwargs):
        value = next(pieces)
        if isinstance(value, Exception):
            raise value
        return value

    with patch.dict(os.environ, {"GEMINI_API_KEY": "key"}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", side_effect=ffmpeg), \
            patch.object(speech, "transcribe_audio", side_effect=transcribe_piece):
        result = speech.transcribe_video_audio(str(video), duration=7300)
    assert "first" in result and "third" in result
    assert t("video_chunk_failed", number=2) in result
    assert t("video_duration_limit") in result
    assert any("7200" in args and "0:a:0" in args and "libopus" in args for args in commands)
    assert any("600" in args and "segment" in args for args in commands)
    assert all(not path.exists() for path in temp_paths)

    with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", side_effect=ffmpeg), \
            patch.object(speech, "transcribe_audio", return_value="x" * 7000):
        result = speech.transcribe_video_audio(str(video), duration=3600)
    assert len(result) == 6000 and t("video_text_truncated") in result
    assert result.endswith(t("video_whisper_limit"))
    assert "1200" in commands[-2] and "7200" not in commands[-2]
    assert all(not path.exists() for path in temp_paths)

    with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", side_effect=ffmpeg), \
            patch.object(speech, "transcribe_audio", return_value="short"):
        result = speech.transcribe_video_audio(str(video), duration=3600)
    assert t("video_whisper_limit") in result

    def mp3_fallback(*args):
        if "libopus" in args:
            return subprocess.CompletedProcess(args, 1, stderr=b"Unknown encoder 'libopus'")
        return ffmpeg(*args)

    with patch.dict(os.environ, {"GEMINI_API_KEY": "key"}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", side_effect=mp3_fallback), \
            patch.object(speech, "transcribe_audio", return_value="mp3 transcript"):
        assert "mp3 transcript" in speech.transcribe_video_audio(str(video))
    assert any("libmp3lame" in args and "32k" in args for args in commands)

    with patch.dict(os.environ, {"GEMINI_API_KEY": "key"}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", return_value=subprocess.CompletedProcess([], 1, stderr=b"Stream map '0:a:0' matches no streams")):
        assert speech.transcribe_video_audio(str(video)) == t("video_no_audio")

    with patch.dict(os.environ, {"GEMINI_API_KEY": "key"}), \
            patch.object(telegram_api, "voice_transcription_available", return_value=True), \
            patch.object(speech, "_ffmpeg", side_effect=FileNotFoundError):
        assert speech.transcribe_video_audio(str(video)) == t("video_no_ffmpeg")


def test_bridge_video_note(folder):
    prompts = []
    video = folder / "note.mp4"
    video.write_bytes(b"video")
    chat_id = 1000000001
    msg = {"chat": {"id": chat_id}, "from": {"id": chat_id},
           "video": {"file_id": "video-file", "duration": 45}}
    state = {str(chat_id): {"language": "ru"}}
    with patch.object(bridge, "tenant_isolated", return_value=True), \
            patch.object(bridge, "LOCAL_BOT_API", False), \
            patch.object(bridge, "handle_whitelist_message", return_value=False), \
            patch.object(bridge.people, "is_allowed", return_value=True), \
            patch.object(bridge.people, "set_profile"), \
            patch.object(bridge, "handle_onboarding", return_value=False), \
            patch.object(bridge, "handle_persona_reply", return_value=False), \
            patch.object(bridge, "download_telegram_file", return_value=str(video)), \
            patch.object(bridge.speech, "transcribe_video_audio", return_value="spoken"), \
            patch.object(bridge, "route_prompt", side_effect=lambda _chat, prompt, _state, **_kw: prompts.append(prompt)):
        assert bridge._process_message_body(msg, state, lambda: None)
    assert len(prompts) == 1
    assert f"[Прикреплено видео: {video}]" in prompts[0]
    assert "[Расшифровка звука видео: spoken]" in prompts[0]
    assert f"ffmpeg -i {video} -vf fps=1/5" in prompts[0]
    assert "этот тип вложения пока не скачивается" not in prompts[0]


def test_inbox(folder):
    assert telegram_api.INBOX_MAX_AGE_S == 86400
    inbox = folder / "inbox"
    inbox.mkdir()
    stale = inbox / "stale"
    fresh = inbox / "fresh"
    stale.write_bytes(b"old")
    fresh.write_bytes(b"new")
    now = time.time()
    os.utime(stale, (now - 86401, now - 86401))
    os.utime(fresh, (now - 86399, now - 86399))
    fd = os.open(inbox, os.O_RDONLY)
    try:
        telegram_api._prune_tenant_inbox(fd, now=now)
    finally:
        os.close(fd)
    assert not stale.exists() and fresh.exists()
    assert telegram_api.INBOX_MAX_BYTES == 500 * 1024 * 1024


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="breaker_speech_") as temporary:
        folder = Path(temporary)
        test_audio(folder)
        test_video(folder)
        test_bridge_video_note(folder)
        test_inbox(folder)
    print("speech/video checks passed")
