"""Native OneBot attachment staging and standalone delivery."""

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

from gateway.platforms._shared import extra_or_secret

logger = logging.getLogger(__name__)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".amr", ".flac", ".aac", ".m2a"}
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".3gp"}


class OutboundSender:
    def __init__(self, protocol):
        self.protocol = protocol

    def file_ref(self, host_path: str, host_dir: str, container_dir: str) -> str:
        """Stage local attachments into the LLBot shared volume when necessary."""
        host_path = str(host_path)
        if not host_dir or not container_dir:
            return self.protocol.build_file_ref(host_path)
        shared_host = os.path.abspath(host_dir)
        abs_host = os.path.abspath(host_path)
        if abs_host == shared_host or abs_host.startswith(shared_host + os.sep):
            relative = os.path.relpath(abs_host, shared_host)
            return self.protocol.build_file_ref(os.path.join(container_dir, relative))
        dest_dir = Path(host_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{uuid.uuid4().hex[:8]}_{Path(host_path).name}"
        shutil.copy2(host_path, dest)
        return self.protocol.build_file_ref(os.path.join(container_dir, dest.name))

    async def _media_segments(self, media_files, host_dir, container_dir, force_document):
        segments = []
        for item in media_files or []:
            if isinstance(item, (tuple, list)):
                if len(item) != 2:
                    raise ValueError("Invalid LLBot media descriptor")
                path, voice = item[0], bool(item[1])
            else:
                path, voice = item, False
            if not isinstance(path, str) or not path or not await asyncio.to_thread(Path(path).is_file):
                raise ValueError("LLBot media file was not found")
            ref = await asyncio.to_thread(self.file_ref, path, host_dir, container_dir)
            ext = Path(path).suffix.lower()
            kind = "file"
            if not force_document:
                if voice or ext in _AUDIO_EXTS:
                    kind = "record"
                elif ext in _IMAGE_EXTS:
                    kind = "image"
                elif ext in _VIDEO_EXTS:
                    kind = "video"
            segments.append({"type": kind, "data": {"file": ref}})
        return segments

    async def _response(self, ws, echo, aiohttp):
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            msg = await ws.receive(timeout=max(0.01, deadline - time.monotonic()))
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    payload = msg.json()
                except (json.JSONDecodeError, ValueError):
                    logger.debug("[LLBot] ignoring invalid standalone frame", exc_info=True)
                    continue
                if isinstance(payload, dict) and payload.get("echo") == echo:
                    return payload
            elif msg.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR}:
                raise ConnectionError("WebSocket closed before response")
        raise TimeoutError("Timed out waiting for response")

    async def send(self, pconfig, chat_id, message, *, thread_id=None, media_files=None,
                   force_document=False):
        """One-shot delivery for cron workers without an in-process gateway."""
        try:
            import aiohttp
        except ImportError:
            return {"error": "LLBot standalone send requires aiohttp"}
        extra = getattr(pconfig, "extra", {}) or {}
        ws_url = extra_or_secret(extra, "ws_url", "LLBOT_WS_URL")
        if not ws_url:
            return {"error": "LLBOT_WS_URL is not configured"}
        token = extra_or_secret(extra, "access_token", "LLBOT_ACCESS_TOKEN")
        host_dir = extra_or_secret(extra, "shared_media_host_dir", "LLBOT_SHARED_MEDIA_HOST_DIR")
        container_dir = extra_or_secret(extra, "shared_media_container_dir", "LLBOT_SHARED_MEDIA_CONTAINER_DIR")
        try:
            scene, numeric_id = self.protocol.parse_chat_id(chat_id)
            action = "send_group_msg" if scene == "group" else "send_private_msg"
            param_key = "group_id" if scene == "group" else "user_id"
            segments = [self.protocol.reply_segment(thread_id)] if thread_id else []
            segments.extend(self.protocol.parse_cq_outbound(message or ""))
            segments.extend(await self._media_segments(media_files, host_dir, container_dir, force_document))
            if not segments:
                return {"error": "No deliverable LLBot content"}
            echo = uuid.uuid4().hex
            headers = {"User-Agent": "HermesAgent/1.0 (LLBot standalone)",
                       **self.protocol.auth_headers(token)}
            async with aiohttp.ClientSession(trust_env=True) as session:
                async with session.ws_connect(ws_url, headers=headers, timeout=20.0, heartbeat=30.0) as ws:
                    await ws.send_str(self.protocol.build_action(
                        action, {param_key: numeric_id, "message": segments}, echo,
                    ))
                    response = await self._response(ws, echo, aiohttp)
            if not self.protocol.response_ok(response):
                wording = response.get("wording") or response.get("message") or "send failed"
                return {"error": f"LLBot standalone send rejected: {wording}"}
            mid = (response.get("data") or {}).get("message_id")
            return {"success": True, "message_id": str(mid) if mid is not None else "",
                    "media_delivered": bool(media_files)}
        except (OSError, ValueError, TimeoutError, aiohttp.ClientError) as exc:
            logger.debug("[LLBot] standalone send failed", exc_info=True)
            return {"error": f"LLBot standalone send failed: {exc}"}
