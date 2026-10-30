"""LLBot sends use native attachment types in gateway and standalone cron paths."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web

from gateway.config import Platform, PlatformConfig
from tests.gateway._plugin_adapter_loader import load_plugin_adapter
from tools.send_message_targets import resolve_send_target
from tools.send_message_tool import _send_to_platform, prepare_send_message_platforms


@pytest.fixture
def llbot():
    prepare_send_message_platforms()
    return load_plugin_adapter("llbot")


def test_native_targets_resolve_without_channel_directory(llbot):
    for target in ("group:12345", "private:67890"):
        assert resolve_send_target("llbot", target) == (target, None, None)
    assert resolve_send_target("llbot", "group:invalid")[2]


@pytest.mark.parametrize("name,voice,forced,kind", [
    ("image.png", False, False, "image"),
    ("speech.mp3", False, False, "record"),
    ("speech.bin", True, False, "record"),
    ("report.pdf", False, False, "file"),
    ("movie.mp4", False, False, "video"),
    ("image.png", False, True, "file"),
])
def test_live_attachment_types(llbot, tmp_path, name, voice, forced, kind):
    media = tmp_path / name
    media.write_bytes(b"attachment")
    adapter = llbot.LLBotAdapter(PlatformConfig(enabled=True))
    adapter._ws = SimpleNamespace(closed=False)
    adapter._running = True
    adapter._call_action = AsyncMock(return_value={
        "status": "ok", "retcode": 0, "data": {"message_id": 42},
    })
    runner = SimpleNamespace(adapters={Platform("llbot"): adapter})
    with patch("gateway.run._gateway_runner_ref", return_value=runner):
        result = asyncio.run(_send_to_platform(
            Platform("llbot"), adapter.config, "group:12345", "caption",
            thread_id="17", media_files=[(str(media), voice)], force_document=forced,
        ))
    assert result.get("success"), result
    assert result.get("media_delivered") is True
    assert not result.get("warnings")
    segments = adapter._call_action.call_args.args[1]["message"]
    assert any(s["type"] == kind for s in segments)
    assert {"type": "reply", "data": {"id": "17"}} in segments


@pytest.mark.parametrize("forced", [False, True])
def test_standalone_media_descriptors_reach_onebot(llbot, tmp_path, monkeypatch, forced):
    monkeypatch.delenv("LLBOT_WS_URL", raising=False)
    files = []
    for name, voice in (("image.png", False), ("speech.mp3", False),
                        ("voice.bin", True), ("report.pdf", False), ("video.3gp", False)):
        path = tmp_path / name
        path.write_bytes(b"attachment")
        files.append((str(path), voice))

    async def run():
        received = []

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            payload = await ws.receive_json()
            received.append(payload)
            await ws.send_json({"echo": payload["echo"], "status": "ok", "retcode": 0,
                                "data": {"message_id": 43}})
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/", handler)
        server = web.AppRunner(app)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        port = server.addresses[0][1]
        config = PlatformConfig(enabled=True, extra={"ws_url": f"ws://127.0.0.1:{port}/"})
        try:
            with patch("gateway.run._gateway_runner_ref", return_value=None):
                result = await _send_to_platform(
                    Platform("llbot"), config, "group:12345", "caption",
                    thread_id="17", media_files=files, force_document=forced,
                )
            assert result.get("success"), result
            assert result.get("media_delivered") is True
            assert not result.get("warnings")
            segments = received[0]["params"]["message"]
            media = [s for s in segments if s["type"] in {"image", "record", "file", "video"}]
            expected = ["file"] * 5 if forced else ["image", "record", "record", "file", "video"]
            assert [s["type"] for s in media] == expected
            assert [s["data"]["file"] for s in media] == [
                llbot.onebot.build_file_ref(path) for path, _ in files
            ]
            assert {"type": "reply", "data": {"id": "17"}} in segments
        finally:
            await server.cleanup()

    asyncio.run(run())
