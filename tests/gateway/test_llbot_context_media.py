"""LLBot context media retains content, attribution and attachment order across routes."""

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from tests.gateway._plugin_adapter_loader import load_plugin_adapter


mod = load_plugin_adapter("llbot")


def segment(kind, **data):
    return {"type": kind, "data": data}


def message(mid, segments, *, addressed=False, group=5):
    return {
        "post_type": "message", "message_type": "group", "group_id": group,
        "user_id": 222, "message_id": mid, "sender": {"nickname": "Alice"},
        "time": 1785315460,
        "message": ([segment("at", qq="111")] if addressed else []) + segments,
    }


def make_adapter(monkeypatch, **settings):
    for key in ("LLBOT_REQUIRE_MENTION", "LLBOT_OBSERVE_UNMENTIONED",
                "LLBOT_OBSERVE_ALLOWED_CHATS", "LLBOT_OBSERVE_DESCRIBE_IMAGES"):
        monkeypatch.delenv(key, raising=False)
    adapter = mod.LLBotAdapter(PlatformConfig(enabled=True, extra={
        "ws_url": "ws://127.0.0.1:3001", "observe_unmentioned": True,
        "observe_allowed_chats": ["5", "6"], "observe_describe_images": False,
        "observe_transcribe_voice": True, **settings,
    }))
    adapter._self_id = "111"
    adapter.handle_message = AsyncMock()
    return adapter


def forwarded(content, *, name="Bob", uid=333):
    return {"sender": {"nickname": name, "user_id": uid},
            "time": 1785315400, "content": content}


def install_forwards(adapter, cards, *, quote=None):
    async def action(name, params, **kwargs):
        if name == "get_forward_msg":
            return {"status": "ok", "retcode": 0,
                    "data": {"messages": cards[params["id"]]}}
        if name == "get_msg":
            return {"status": "ok", "retcode": 0, "data": {
                "user_id": 444, "sender": {"nickname": "Carol"}, "message": quote,
            }}
        raise AssertionError(f"Unexpected OneBot action: {name}")
    adapter._call_action = AsyncMock(side_effect=action)


async def route_card(adapter, route):
    if route == "background":
        await adapter._handle_inbound_message(message("observed", [segment("forward", id="F")]))
        await adapter._handle_inbound_message(message(
            "trigger", [segment("text", text="看看前面的内容")], addressed=True,
        ))
    elif route == "quote":
        await adapter._handle_inbound_message(message(
            "trigger", [segment("reply", id="quoted"), segment("text", text="看看这条")],
            addressed=True,
        ))
    else:
        await adapter._handle_inbound_message(message("trigger", [segment("forward", id="F")], addressed=True))
    return adapter.handle_message.await_args.args[0]


@pytest.mark.parametrize("route", ["background", "trigger", "quote"])
@pytest.mark.parametrize("nested", [False, True])
def test_forward_image_has_one_marker_and_matching_path(monkeypatch, route, nested):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_image = AsyncMock(return_value="/cache/image.jpg")
    leaf = [forwarded([segment("image", file="image.jpg")])]
    install_forwards(adapter, {
        "F": [forwarded([segment("forward", id="N")])] if nested else leaf,
        "N": leaf,
    }, quote=[segment("forward", id="F")])
    event = asyncio.run(route_card(adapter, route))
    text = event.text + "\n" + (event.channel_context or "")
    assert "[[IMG]]" not in text
    assert '"sender": "Bob (QQ 333)"' in text
    if route == "background":
        assert text.count("[背景图1]") == 1
        assert "[背景图2" not in text
        assert "背景图1: /cache/image.jpg" in text
        assert event.media_urls == []
    else:
        assert text.count("[输入图片1]") == 1
        assert "[输入图片2]" not in text
        assert event.media_urls == ["/cache/image.jpg"]


@pytest.mark.parametrize("route", ["background", "trigger", "quote"])
def test_forward_file_path_survives_long_text(monkeypatch, route):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_file = AsyncMock(return_value="/cache/documents/资料.pdf")
    install_forwards(adapter, {"F": [forwarded([
        segment("text", text="很长的文字" * 150),
        segment("file", file="doc.pdf", file_id="doc", name="资料.pdf"),
    ])]}, quote=[segment("forward", id="F")])
    event = asyncio.run(route_card(adapter, route))
    text = event.text + "\n" + (event.channel_context or "")
    if route == "background":
        assert "[文件:资料.pdf]" in text
        adapter._resolve_file.assert_not_awaited()
    else:
        assert "[文件:资料.pdf → /cache/documents/资料.pdf]" in text
        adapter._resolve_file.assert_awaited_once_with(
            {"file": "doc.pdf", "file_id": "doc", "name": "资料.pdf"}, group_id=5,
        )


@pytest.mark.parametrize("route", ["background", "trigger", "quote"])
def test_nested_forward_voice_is_transcribed_in_its_sender_context(monkeypatch, route):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.ogg")
    install_forwards(adapter, {
        "F": [forwarded([segment("forward", id="N")])],
        "N": [forwarded([segment("record", file="voice.amr")], name="David", uid=777)],
    }, quote=[segment("forward", id="F")])
    with patch("speech.transcription.transcriber.transcribe_audio", return_value={
        "success": True, "transcript": "明天讨论 Hermes API。", "provider": "fish-audio",
    }) as transcribe:
        event = asyncio.run(route_card(adapter, route))
    text = event.text + "\n" + (event.channel_context or "")
    assert "[voice transcript]" in text
    assert "明天讨论 Hermes API。" in text
    assert '"sender": "David (QQ 777)"' in text
    assert event.media_urls == []
    transcribe.assert_called_once_with("/cache/audio/voice.ogg", None, "gateway")


def test_background_voice_stt_is_context_only_and_group_isolated(monkeypatch):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.ogg")

    async def run():
        await adapter._handle_inbound_message(message("voice", [segment("record", file="v.amr")]))
        adapter.handle_message.assert_not_awaited()
        await adapter._handle_inbound_message(message("other", [segment("text", text="你好")], addressed=True, group=6))
        other = adapter.handle_message.await_args.args[0]
        assert "明天" not in (other.channel_context or "")
        await adapter._handle_inbound_message(message("same", [segment("text", text="接着说")], addressed=True))
        return adapter.handle_message.await_args.args[0]

    with patch("speech.transcription.transcriber.transcribe_audio", return_value={
        "success": True, "transcript": "明天再说", "provider": "fish-audio",
    }) as transcribe:
        event = asyncio.run(run())
    assert "[Alice (QQ 222)]" in event.channel_context
    assert '[voice transcript] "明天再说"' in event.channel_context
    assert event.media_urls == []
    transcribe.assert_called_once()


def test_buffer_caption_quotes_keep_forward_json_valid(monkeypatch):
    adapter = make_adapter(monkeypatch, observe_describe_images=True)
    adapter._resolve_image = AsyncMock(return_value="/cache/image.jpg")
    adapter._describe_image_caption = AsyncMock(return_value='牌子写着 "你好"\n第二行')
    install_forwards(adapter, {"F": [forwarded([segment("image", file="image.jpg")])]})

    async def run():
        await adapter._handle_inbound_message(message("observed", [segment("forward", id="F")]))
        await asyncio.gather(*adapter._describe_tasks)
        await adapter._handle_inbound_message(message("trigger", [segment("text", text="看看")], addressed=True))
        return adapter.handle_message.await_args.args[0]

    event = asyncio.run(run())
    block = re.search(r"```json\n(.*?)\n```", event.channel_context, re.DOTALL).group(1)
    nodes = json.loads(block)
    assert nodes[0]["content"] == '[背景图1: 牌子写着 "你好"\n第二行]'


@pytest.mark.parametrize("route", ["trigger", "quote"])
def test_nested_forward_group_file_is_downloaded_and_readable(monkeypatch, route):
    adapter = make_adapter(monkeypatch)
    install_forwards(adapter, {
        "F": [forwarded([segment("forward", id="N")])],
        "N": [forwarded([segment("file", file="source.pdf", file_id="file-id", name="资料.pdf")])],
    }, quote=[segment("forward", id="F")])
    action = adapter._call_action.side_effect

    async def with_file_url(name, params, **kwargs):
        if name == "get_group_file_url":
            assert params == {"group_id": 5, "file_id": "file-id"}
            return {"status": "ok", "retcode": 0, "data": {"url": "https://files.example/doc"}}
        return await action(name, params, **kwargs)

    adapter._call_action.side_effect = with_file_url
    adapter._download_bytes = AsyncMock(return_value=b"%PDF-file-content")
    event = asyncio.run(route_card(adapter, route))
    text = event.text + "\n" + (event.channel_context or "")
    cached = re.search(r"\[文件:资料.pdf → ([^\]]+)\]", text).group(1)
    assert Path(cached).read_bytes() == b"%PDF-file-content"
    adapter._download_bytes.assert_awaited_once_with("https://files.example/doc")


def test_pending_voice_preserves_order_and_survives_a_short_drain_wait(monkeypatch):
    adapter = make_adapter(monkeypatch)
    monkeypatch.setattr(mod.context_media, "OBSERVE_WAIT_SECONDS", 0)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def resolve(_segment):
            entered.set()
            await release.wait()
            return "/cache/audio/pending.ogg"

        adapter._resolve_record = AsyncMock(side_effect=resolve)
        pending = asyncio.create_task(adapter._handle_inbound_message(
            message("voice", [segment("record", file="pending.amr")]),
        ))
        await entered.wait()
        await adapter._handle_inbound_message(message("second", [segment("text", text="第二条背景消息")]))
        await adapter._handle_inbound_message(message("first-trigger", [segment("text", text="看看")], addressed=True))
        first = adapter.handle_message.await_args.args[0]
        assert first.channel_context.index("消息媒体处理中") < first.channel_context.index("第二条背景消息")
        assert len(adapter._observed["group:5"]) == 1
        release.set()
        await pending
        await adapter._handle_inbound_message(message("next-trigger", [segment("text", text="继续")], addressed=True))
        second = adapter.handle_message.await_args.args[0]
        assert '[voice transcript] "现在转写完成"' in second.channel_context
        assert "第二条背景消息" not in second.channel_context
        assert not adapter._observed.get("group:5")

    with patch("speech.transcription.transcriber.transcribe_audio", return_value={
        "success": True, "transcript": "现在转写完成", "provider": "fish-audio",
    }):
        asyncio.run(run())


def test_trigger_snapshot_excludes_messages_received_while_waiting(monkeypatch):
    adapter = make_adapter(monkeypatch)
    original_wait = mod.context_media.wait_for_observed

    async def run():
        entered, release, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def resolve(_segment):
            entered.set()
            await release.wait()
            return "/cache/audio/early.ogg"

        async def wait(rows):
            draining.set()
            await original_wait(rows)

        adapter._resolve_record = AsyncMock(side_effect=resolve)
        monkeypatch.setattr(mod.context_media, "wait_for_observed", wait)
        voice = asyncio.create_task(adapter._handle_inbound_message(
            message("early", [segment("record", file="early.amr")]),
        ))
        await entered.wait()
        trigger = asyncio.create_task(adapter._handle_inbound_message(
            message("trigger", [segment("text", text="看看")], addressed=True),
        ))
        await draining.wait()
        await adapter._handle_inbound_message(message("late", [segment("text", text="触发之后的消息")]))
        release.set()
        await voice
        await trigger
        first = adapter.handle_message.await_args.args[0]
        assert "早先的语音" in first.channel_context
        assert "触发之后的消息" not in first.channel_context
        await adapter._handle_inbound_message(message("next", [segment("text", text="继续")], addressed=True))
        assert "触发之后的消息" in adapter.handle_message.await_args.args[0].channel_context

    with patch("speech.transcription.transcriber.transcribe_audio", return_value={
        "success": True, "transcript": "早先的语音", "provider": "fish-audio",
    }):
        asyncio.run(run())


@pytest.mark.parametrize("result, marker", [
    ({"success": False, "error": "provider unavailable"}, "自动转写失败"),
    ({"success": True, "transcript": "  "}, "未识别到可用文字"),
])
def test_voice_failure_does_not_invent_content_or_block_the_trigger(monkeypatch, result, marker):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_record = AsyncMock(return_value="/cache/audio/voice.ogg")

    async def run():
        await adapter._handle_inbound_message(message("voice", [segment("record", file="v.amr")]))
        await adapter._handle_inbound_message(message("trigger", [segment("text", text="继续")], addressed=True))
        return adapter.handle_message.await_args.args[0]

    with patch("speech.transcription.transcriber.transcribe_audio", return_value=result):
        event = asyncio.run(run())
    assert marker in event.channel_context
    assert "[voice transcript]" not in event.channel_context


def test_context_voice_respects_global_stt_disable(monkeypatch):
    adapter = make_adapter(monkeypatch)
    adapter._resolve_record = AsyncMock()

    with (
        patch("speech.transcription.transcriber.is_stt_enabled", return_value=False),
        patch("speech.transcription.transcriber.transcribe_audio") as transcribe,
    ):
        asyncio.run(adapter._handle_inbound_message(message("voice", [segment("record", file="v.amr")])))
    transcribe.assert_not_called()
    adapter._resolve_record.assert_not_awaited()
    assert "自动转写已关闭" in adapter._observed["group:5"][0].line


def test_disconnect_cancels_inbound_voice_enrichment(monkeypatch):
    adapter = make_adapter(monkeypatch)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def resolve(_segment):
            entered.set()
            await release.wait()
            return "/cache/audio/voice.ogg"

        adapter._resolve_record = AsyncMock(side_effect=resolve)
        adapter._dispatch_event(message("voice", [segment("record", file="v.amr")]))
        await entered.wait()
        tasks = list(adapter._inbound_tasks)
        assert tasks
        await adapter.disconnect()
        assert all(task.done() for task in tasks)
        adapter.handle_message.assert_not_awaited()

    asyncio.run(run())
