"""Media enrichment and ordered observation records for LLBot conversation context."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


logger = logging.getLogger(__name__)
IMAGE_PLACEHOLDER = "[[IMG]]"
OBSERVE_WAIT_SECONDS = 15.0


def speaker_note(speaker, message_type, parsed, wake_match):
    """Retain QQ identity and distinguish direct mentions, @all and wake words."""
    if message_type != "group":
        return f"[{speaker}]"
    if parsed.mentioned_all:
        return f"[{speaker} @全体成员]"
    if parsed.mentioned_self:
        return f"[{speaker} @你]"
    return f"[{speaker} 提到了你]" if wake_match else ""


class ContextSegmentRendererMixin:
    async def _render_context_segment(self, kind, data, **options):
        handler = {
            "text": self._context_text, "image": self._context_image,
            "record": self._context_record, "file": self._context_file, "at": self._context_at,
        }.get(kind)
        return await handler(data, **options) if handler else None

    async def _context_text(self, data, **options):
        return str(data.get("text", "")), None

    async def _context_image(self, data, **options):
        path = await self._resolve_image(data)
        return (IMAGE_PLACEHOLDER, path) if path else ("[图]", None)

    async def _context_record(self, data, *, resolve_files, **options):
        text = (await self._context_voice.render(self, data)
                if resolve_files or self.observe_transcribe_voice else "[语音]")
        return text, None

    async def _context_file(self, data, *, resolve_files, group_id, **options):
        name = data.get("name") or data.get("file") or "文件"
        path = await self._resolve_file(data, group_id=group_id) if resolve_files else None
        return (f"[文件:{name} → {path}]" if path else f"[文件:{name}]"), None

    async def _context_at(self, data, *, include_self, **options):
        qq = str(data.get("qq", "")).strip()
        if qq.lower() == "all":
            return "@全体成员", None
        if qq and (include_self or qq != (self._self_id or "")):
            name = data.get("name") or ""
            return (f"@{name}(QQ {qq})" if name else f"@QQ {qq}"), None
        return None


@dataclass(eq=False)
class ObservedMessage:
    line: str
    images: list[Any] = field(default_factory=list)
    ready: asyncio.Event = field(default_factory=asyncio.Event)


async def wait_for_observed(rows):
    """Wait briefly for this trigger's snapshot, leaving slow work for a later turn."""
    watches = [asyncio.create_task(row.ready.wait()) for row in rows if not row.ready.is_set()]
    if not watches:
        return
    try:
        await asyncio.wait(watches, timeout=OBSERVE_WAIT_SECONDS)
    finally:
        for task in watches:
            task.cancel()
        await asyncio.gather(*watches, return_exceptions=True)


class NodeTextBudget:
    """Limit a node's plain text without cutting a media marker or cached path."""

    def __init__(self, limit):
        self.remaining = limit

    def clip(self, text):
        if not text or self.remaining <= 0:
            return ""
        result = text[:self.remaining]
        self.remaining -= len(text)
        return result + ("…" if self.remaining < 0 else "")


def forward_tokens(block, image_paths):
    """Associate paths with the placeholders already inside the serialized forward."""
    chunks = block.split(IMAGE_PLACEHOLDER)
    return [(chunk + IMAGE_PLACEHOLDER, path) for chunk, path in zip(chunks, image_paths)] + [
        (chunks[-1], None)
    ]


def render_observe_images(line, images, start_n):
    """Replace inline image references, escaping captions inside forward JSON strings."""
    refs = iter(images)
    number = start_n
    legend = []

    def replace(_match, *, in_json):
        nonlocal number
        img = next(refs, None)
        if img is None:
            return "[图]"
        number += 1
        legend.append((number, img.path))
        marker = f"[背景图{number}: {img.caption}]" if img.caption else f"[背景图{number}]"
        return json.dumps(marker, ensure_ascii=False)[1:-1] if in_json else marker

    chunks = re.split(r"(```json\n[\s\S]*?\n```)", line)
    rendered = []
    for i, chunk in enumerate(chunks):
        rendered.append(re.sub(
            re.escape(IMAGE_PLACEHOLDER),
            lambda match: replace(match, in_json=bool(i % 2)),
            chunk,
        ))
    return "".join(rendered), number, legend


class ContextVoiceTranscriber:
    """Share bounded STT work for repeated voice references within one adapter/profile."""

    def __init__(self):
        self._semaphore = asyncio.Semaphore(2)
        self._cache = OrderedDict()
        self._inflight = {}

    async def render(self, adapter, segment):
        key = str(segment.get("file") or segment.get("file_id") or segment.get("url") or "")
        if not key:
            key = json.dumps(segment, sort_keys=True)
        cached = self._cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < 300:
            self._cache.move_to_end(key)
            return cached[1]
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._load(adapter, segment))
            self._inflight[key] = task
        try:
            note = await asyncio.shield(task)
        finally:
            if task.done():
                self._inflight.pop(key, None)
        self._cache[key] = (time.monotonic(), note)
        self._cache.move_to_end(key)
        while len(self._cache) > 64:
            self._cache.popitem(last=False)
        return note

    async def _load(self, adapter, segment):
        from speech.transcription.transcriber import is_stt_enabled, transcribe_audio

        async with self._semaphore:
            if not is_stt_enabled():
                return "[语音: 自动转写已关闭]"
            path = await adapter._resolve_record(segment)
            if not path:
                return "[语音: 音频获取失败]"
            try:
                # The adapter's receive task owns the profile scope; to_thread carries it to STT.
                result = await asyncio.to_thread(transcribe_audio, path, None, "gateway")
            except Exception:
                logger.exception("[LLBot] context voice STT failed")
                result = {"success": False}
            if result.get("success"):
                transcript = (result.get("transcript") or "").strip()
                if transcript:
                    return "[voice transcript] " + json.dumps(transcript, ensure_ascii=False)
                return "[语音: 未识别到可用文字]"
            logger.info("[LLBot] context voice STT failed; preserving the cached audio reference")
            from terminal_backends.credential_files import to_agent_visible_cache_path
            return f"[语音: 自动转写失败，音频已缓存 {to_agent_visible_cache_path(path)}]"

    async def close(self):
        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight.clear()
