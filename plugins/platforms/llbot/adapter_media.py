"""LLBot media resolution; filesystem and codec work runs off the gateway loop."""

import asyncio
import base64
import logging
import os
from pathlib import Path

from gateway.platforms.base import (
    cache_audio_from_bytes, cache_audio_from_url, cache_document_from_bytes,
    cache_image_from_bytes, cache_image_from_url,
)

logger = logging.getLogger(__name__)


def voice_mime_type(path):
    return {".amr": "audio/amr", ".awb": "audio/amr-wb", ".mp3": "audio/mpeg",
            ".wav": "audio/wav", ".m4a": "audio/mp4", ".opus": "audio/opus"}.get(
                Path(path).suffix.lower(), "audio/ogg")


def _cache_source(cache, source, *, encoded=False, local=False, **kwargs):
    if local:
        source = Path(source).read_bytes()
    elif encoded:
        source = base64.b64decode(source, validate=True)
    return cache(source, **kwargs)


def _vision_image(path):
    from tools.vision_tools import (
        _EMBED_MAX_DIMENSION, _EMBED_TARGET_BYTES, _detect_image_mime_type,
        _image_exceeds_dimension, _image_to_base64_data_url, _resize_image_for_vision,
    )

    image = Path(path)
    if not image.is_file():
        return None
    mime = _detect_image_mime_type(image)
    if not mime:
        return None
    data = _image_to_base64_data_url(image, mime_type=mime)
    if len(data) > _EMBED_TARGET_BYTES or _image_exceeds_dimension(image, _EMBED_MAX_DIMENSION):
        data = _resize_image_for_vision(
            image, mime_type=mime, max_base64_bytes=_EMBED_TARGET_BYTES,
            max_dimension=_EMBED_MAX_DIMENSION,
        )
    return data


class MediaResolverMixin:
    async def _describe_image_caption(self, path):
        """Resolve the configured auxiliary vision model and degrade to a path on failure."""
        try:
            from agent.auxiliary_client import async_call_llm, extract_content_or_reasoning

            data_url = await asyncio.to_thread(_vision_image, path)
            if not data_url:
                return None
            messages = [{"role": "user", "content": [
                {"type": "text", "text": "用一句简短的中文描述这张图片的核心内容(≤30字，只描述看得见的内容)"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}]
            response = await async_call_llm(
                task="vision", messages=messages, temperature=0.1, max_tokens=80, timeout=30,
            )
            return (extract_content_or_reasoning(response) or "").strip()[:60] or None
        except Exception:
            logger.debug("[LLBot] image description unavailable for %s", path, exc_info=True)
            return None

    def _shared_media_enabled(self):
        return bool(self.shared_media_host_dir and self.shared_media_container_dir)

    def _to_host_path(self, path):
        if not path or not self._shared_media_enabled():
            return path
        container = self.shared_media_container_dir.rstrip("/")
        if str(path) == container or str(path).startswith(container + "/"):
            relative = str(path)[len(container):].lstrip("/")
            return os.path.join(self.shared_media_host_dir, relative) if relative else self.shared_media_host_dir
        return str(path)

    def _prepare_outbound_file(self, host_path):
        return self._outbound_sender.file_ref(
            host_path, self.shared_media_host_dir, self.shared_media_container_dir,
        )

    async def _cache_document(self, source, name, **kwargs):
        return await asyncio.to_thread(
            _cache_source, cache_document_from_bytes, source, filename=name, **kwargs,
        )

    async def _resolve_group_file(self, segment_data, group_id, name):
        file_id = str(segment_data.get("file_id") or "").strip()
        if group_id is None or not file_id:
            return None
        try:
            response = await self._call_action(
                "get_group_file_url", {"group_id": group_id, "file_id": file_id}, timeout=20.0,
            )
            if self._protocol.response_ok(response):
                url = (response.get("data") or {}).get("url")
                if url:
                    return await self._cache_document(await self._download_bytes(url), name)
        except Exception:
            logger.debug("[LLBot] group file resolution failed", exc_info=True)
        return None

    async def _resolve_file(self, segment_data, group_id=None):
        """Use group-file URLs first: LLBot's generic get_file rejects group-file elements."""
        ref = self._protocol.best_file_ref(segment_data)
        name = segment_data.get("name") or segment_data.get("file") or "file"
        group_file = await self._resolve_group_file(segment_data, group_id, name)
        if group_file:
            return group_file
        if ref and ref.startswith(("http://", "https://")):
            try:
                return await self._cache_document(await self._download_bytes(ref), name)
            except Exception:
                logger.debug("[LLBot] direct file download failed", exc_info=True)
        if segment_data.get("base64"):
            try:
                return await self._cache_document(segment_data["base64"], name, encoded=True)
            except (OSError, ValueError, TypeError):
                logger.debug("[LLBot] inline file decode failed", exc_info=True)
        if not ref:
            return None
        try:
            response = await self._call_action("get_file", {"file": ref, "download": True}, timeout=20.0)
            if not self._protocol.response_ok(response):
                return None
            data = response.get("data") or {}
            name = data.get("file_name") or name
            if data.get("url"):
                return await self._cache_document(await self._download_bytes(data["url"]), name)
            if data.get("base64"):
                return await self._cache_document(data["base64"], name, encoded=True)
            if data.get("file"):
                return await self._cache_document(self._to_host_path(data["file"]), name, local=True)
        except Exception:
            logger.debug("[LLBot] get_file resolution failed", exc_info=True)
        return None

    async def _cache_media(self, source, kind, ext, **kwargs):
        cache = cache_image_from_bytes if kind == "image" else cache_audio_from_bytes
        return await asyncio.to_thread(_cache_source, cache, source, ext=ext, **kwargs)

    async def _download_media(self, url, kind, ext):
        cache = cache_image_from_url if kind == "image" else cache_audio_from_url
        return await cache(url, ext=self._ext_from_url(url, ext))

    async def _resolve_media(self, segment_data, kind):
        """Resolve direct URLs, inline base64 and LLBot's get_image/get_record results."""
        ref = self._protocol.best_file_ref(segment_data)
        ext = ".jpg" if kind == "image" else ".ogg"
        if ref and ref.startswith(("http://", "https://")):
            try:
                return await self._download_media(ref, kind, ext)
            except Exception:
                logger.debug("[LLBot] direct %s download failed", kind, exc_info=True)
        if segment_data.get("base64"):
            try:
                return await self._cache_media(
                    segment_data["base64"], kind, self._ext_from_url(ref, ext), encoded=True,
                )
            except (OSError, ValueError, TypeError):
                logger.debug("[LLBot] inline %s decode failed", kind, exc_info=True)
        if not ref or ref.startswith(("file://", "http://", "https://", "base64://")):
            return None
        action = "get_image" if kind == "image" else "get_record"
        try:
            params = {"file": ref}
            if kind == "record":
                params["out_format"] = "mp3"
            response = await self._call_action(action, params, timeout=20.0)
            if not self._protocol.response_ok(response):
                return None
            data = response.get("data") or {}
            if data.get("url"):
                return await self._download_media(data["url"], kind, ".mp3" if kind == "record" else ext)
            if data.get("base64"):
                return await self._cache_media(data["base64"], kind, ext, encoded=True)
            if data.get("file"):
                return await self._cache_media(
                    self._to_host_path(data["file"]), kind, self._ext_from_url(data["file"], ext), local=True,
                )
        except Exception:
            logger.debug("[LLBot] %s resolution failed", action, exc_info=True)
        return None

    @staticmethod
    def _ext_from_url(ref, default):
        if not ref:
            return default
        lower = ref.lower().split("?", 1)[0]
        extensions = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
                      ".mp3", ".wav", ".m4a", ".ogg", ".amr", ".opus", ".flac", ".aac")
        return next((ext for ext in extensions if lower.endswith(ext)), default)

    async def _download_bytes(self, url):
        from tools.url_safety import is_safe_url
        if not is_safe_url(url):
            raise ValueError("Blocked unsafe URL (SSRF protection)")
        import httpx
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            response = await client.get(url, headers={"User-Agent": "HermesAgent/1.0"})
            response.raise_for_status()
            return response.content
