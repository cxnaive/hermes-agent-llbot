"""Addressed LLBot voice reaches the gateway STT path without changing group admission."""

import asyncio
import base64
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
    with patch("speech.transcription.transcriber.transcribe_audio", return_value={
        "success": True, "transcript": "你好，Hermes。", "provider": "fish-audio",
    }):
        enriched, raw_transcripts = asyncio.run(
            runner._enrich_message_with_transcription(event.text, event.media_urls)
        )
    assert raw_transcripts == ["你好，Hermes。"]
    assert '[voice transcript] "你好，Hermes。"' in enriched
    assert "[Alice (QQ 222) @你]" in enriched


def test_private_amr_voice_keeps_audio_type_and_enters_stt(monkeypatch):
    monkeypatch.delenv("LLBOT_REQUIRE_MENTION", raising=False)
    adapter = LLBotAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:3001"}))
    adapter.handle_message = AsyncMock()
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.amr")

    asyncio.run(adapter._handle_inbound_message({
        "post_type": "message", "message_type": "private", "user_id": 222,
        "message_id": "voice", "sender": {"nickname": "Alice"},
        "message": [{"type": "record", "data": {"file": "voice.ogg"}}],
    }))
    event = adapter.handle_message.await_args.args[0]
    assert event.source.chat_id == "private:222"
    assert event.media_urls == ["/cache/audio/voice.amr"]
    assert event.media_types == ["audio/amr"]
    assert _event_media_is_stt_input(event, 0)


def test_private_amr_bytes_are_cached_with_real_extension(monkeypatch, tmp_path):
    from gateway.platforms import base

    monkeypatch.setattr(base, "AUDIO_CACHE_DIR", tmp_path)
    adapter = LLBotAdapter(PlatformConfig(enabled=True, extra={"ws_url": "ws://127.0.0.1:3001"}))
    adapter.handle_message = AsyncMock()
    audio = b"#!AMR\n" + b"\0" * 32

    asyncio.run(adapter._handle_inbound_message({
        "post_type": "message", "message_type": "private", "user_id": 222,
        "message_id": "voice-bytes", "sender": {"nickname": "Alice"},
        "message": [{"type": "record", "data": {
            "file": "voice.ogg", "base64": base64.b64encode(audio).decode("ascii"),
        }}],
    }))
    event = adapter.handle_message.await_args.args[0]
    assert event.media_urls[0].endswith(".amr")
    assert event.media_types == ["audio/amr"]
    assert _event_media_is_stt_input(event, 0)
    assert (tmp_path / event.media_urls[0].rsplit("/", 1)[-1]).read_bytes() == audio
