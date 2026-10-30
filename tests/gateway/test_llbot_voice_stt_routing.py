"""Addressed LLBot voice reaches the gateway STT path without changing group admission."""

import asyncio
from unittest.mock import AsyncMock, patch

from gateway.config import PlatformConfig
from gateway.run import _event_media_is_stt_input
from tests.gateway._plugin_adapter_loader import load_plugin_adapter


LLBotAdapter = load_plugin_adapter("llbot").LLBotAdapter


def test_addressed_group_voice_reaches_stt_without_waking_on_unaddressed_voice(monkeypatch):
    monkeypatch.delenv("LLBOT_REQUIRE_MENTION", raising=False)
    adapter = LLBotAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:3001"}))
    adapter._self_id = "111"
    adapter.handle_message = AsyncMock()
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.ogg")

    def payload(message_id, addressed):
        segments = ([{"type": "at", "data": {"qq": "111"}}] if addressed else [])
        segments.append({"type": "record", "data": {"file": "voice.amr"}})
        return {"post_type": "message", "message_type": "group", "group_id": 5,
                "user_id": 222, "message_id": message_id, "sender": {"nickname": "Alice"},
                "message": segments}

    asyncio.run(adapter._handle_inbound_message(payload("unaddressed", False)))
    adapter.handle_message.assert_not_awaited()

    asyncio.run(adapter._handle_inbound_message(payload("addressed", True)))
    event = adapter.handle_message.await_args.args[0]
    assert event.source.chat_id == "group:5"
    assert event.media_urls == ["/cache/audio/voice.ogg"]
    assert event.media_types == ["audio/ogg"]
    assert _event_media_is_stt_input(event, 0)


def test_llbot_voice_transcript_is_labeled_before_model_input(monkeypatch):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner

    monkeypatch.delenv("LLBOT_REQUIRE_MENTION", raising=False)
    adapter = LLBotAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:3001"}))
    adapter._self_id = "111"
    adapter.handle_message = AsyncMock()
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.ogg")
    asyncio.run(adapter._handle_inbound_message({
        "post_type": "message", "message_type": "group", "group_id": 5,
        "user_id": 222, "message_id": "voice", "sender": {"nickname": "Alice"},
        "message": [
            {"type": "at", "data": {"qq": "111"}},
            {"type": "record", "data": {"file": "voice.amr"}},
        ],
    }))
    event = adapter.handle_message.await_args.args[0]
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True)
    with patch("tools.transcription_tools.transcribe_audio", return_value={
        "success": True, "transcript": "你好，Hermes。", "provider": "fish-audio",
    }):
        enriched, raw_transcripts = asyncio.run(
            runner._enrich_message_with_transcription(event.text, event.media_urls)
        )
    assert raw_transcripts == ["你好，Hermes。"]
    assert '[voice transcript] "你好，Hermes。"' in enriched
    assert "[Alice (QQ 222) @你]" in enriched
