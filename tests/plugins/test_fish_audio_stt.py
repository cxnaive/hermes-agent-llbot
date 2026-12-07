"""Fish STT dispatches through Hermes with profile-scoped credentials and audio bytes."""

import io
import json
import shutil
import threading
import wave
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import hermes_yaml as yaml


@pytest.fixture
def fish_asr_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            message = BytesParser(policy=default).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
            )
            parts = {part.get_param("name", header="content-disposition"): part
                     for part in message.iter_parts()}
            seen.append({
                "path": self.path,
                "authorization": self.headers["Authorization"],
                "model": self.headers["model"],
                "audio": parts["audio"].get_payload(decode=True),
                "fields": {name: part.get_content() for name, part in parts.items() if name != "audio"},
            })
            if self.headers["Authorization"] == "Bearer fail-key":
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"message": self.headers["Authorization"]}).encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"text": "你好，Hermes。", "duration": 0.3}).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _home(path, api_url, model):
    source = Path(__file__).resolve().parents[2] / "plugins" / "fish-audio"
    shutil.copytree(source, path / "plugins/fish-audio",
                    ignore=shutil.ignore_patterns("tests", ".git", ".pytest_cache", "__pycache__", "*.pyc"))
    (path / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"enabled": ["fish-audio"], "entries": {
            "fish-audio": {"settings": {"api_url": api_url, "transcription_model": model}}}},
        "stt": {"enabled": True, "provider": "fish-audio", "language": ""},
    }), encoding="utf-8")
    return path


def _audio_file(path):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\0\0" * 4800)
    path.write_bytes(output.getvalue())
    return path


def _transcribe(home, key, audio):
    from agent.secret_scope import (reset_multiplex_context, reset_secret_scope,
                                    set_multiplex_context, set_secret_scope)
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.plugins import discover_plugins
    from speech.transcription.transcriber import transcribe_audio

    home_token = set_hermes_home_override(home)
    secret_token = set_secret_scope({"FISH_AUDIO_API_KEY": key}, profile_home=str(home))
    multiplex_token = set_multiplex_context(True)
    try:
        discover_plugins()
        return transcribe_audio(str(audio), source="gateway")
    finally:
        reset_multiplex_context(multiplex_token)
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


def test_fish_stt_real_dispatch_and_a_b_a_profile_isolation(tmp_path, monkeypatch, fish_asr_server):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    monkeypatch.setenv("FISH_AUDIO_API_KEY", "wrong-launch-key")
    url, seen = fish_asr_server
    a = _home(tmp_path / "a", url, "transcribe-1-pro")
    b = _home(tmp_path / "b", url, "transcribe-1")
    audio = _audio_file(tmp_path / "voice.wav")
    for home, key, model in ((a, "key-a", "transcribe-1-pro"),
                             (b, "key-b", "transcribe-1"),
                             (a, "key-a", "transcribe-1-pro")):
        result = _transcribe(home, key, audio)
        assert result == {"success": True, "transcript": "你好，Hermes。", "provider": "fish-audio"}
        request = seen[-1]
        assert (request["path"], request["authorization"], request["model"]) == (
            "/v1/asr", f"Bearer {key}", model)
        assert request["audio"] == audio.read_bytes()
        assert "language" not in request["fields"]
        assert request["fields"]["ignore_timestamps"] == "true"
        if model == "transcribe-1-pro":
            assert request["fields"]["diarize"] == "false"
            assert request["fields"]["tag_audio_events"] == "false"
        else:
            assert "diarize" not in request["fields"]
            assert "tag_audio_events" not in request["fields"]


def test_fish_stt_http_error_redacts_secret(tmp_path, monkeypatch, fish_asr_server):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    url, _ = fish_asr_server
    home = _home(tmp_path / "a", url, "transcribe-1-pro")
    result = _transcribe(home, "fail-key", _audio_file(tmp_path / "voice.wav"))
    assert result["success"] is False
    assert "401" in result["error"]
    assert "fail-key" not in str(result)
