"""Session-key Mem0 retains profile scope across configuration and background workers."""

import json

from agent.secret_scope import get_secret, reset_secret_scope, set_secret_scope
from hermes_constants import (
    get_hermes_home, reset_hermes_home_override, set_hermes_home_override,
)
from plugins.memory import load_memory_provider


def test_bom_config_is_available_and_keeps_chat_scope(tmp_path, monkeypatch):
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    (tmp_path / "mem0.json").write_text(
        json.dumps({"api_key": "test-file-key", "agent_id": "custom"}), encoding="utf-8-sig",
    )
    home_token = set_hermes_home_override(tmp_path)
    secret_token = set_secret_scope({}, profile_home=str(tmp_path))
    try:
        provider = load_memory_provider("session-key-mem0")
        assert provider is not None
        assert provider.is_available()
        provider.initialize("test", gateway_session_key="group:5:222")
        assert provider._api_key == "test-file-key"
        assert provider._write_filters() == {"user_id": "group:5:222", "agent_id": "custom"}
    finally:
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


def test_credentials_and_workers_use_served_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM0_API_KEY", "launch-key")
    seen = []

    class Client:
        def search(self, **kwargs):
            seen.append(("search", get_hermes_home(), get_secret("MEM0_API_KEY"), kwargs["filters"]))
            return [{"memory": "remembered"}]

        def add(self, messages, **kwargs):
            seen.append(("add", get_hermes_home(), get_secret("MEM0_API_KEY"), kwargs))

    home_token = set_hermes_home_override(tmp_path)
    secret_token = set_secret_scope({"MEM0_API_KEY": "served-key"}, profile_home=str(tmp_path))
    try:
        provider = load_memory_provider("session-key-mem0")
        provider.initialize("test", gateway_session_key="group:6")
        assert provider._api_key == "served-key"
        provider._client = Client()
        provider.queue_prefetch("question")
        provider.sync_turn("hello", "world")
    finally:
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)
    provider.shutdown()
    assert sorted(seen) == [
        ("add", tmp_path, "served-key", {"user_id": "group:6", "agent_id": "hermes"}),
        ("search", tmp_path, "served-key", {"user_id": "group:6"}),
    ]
