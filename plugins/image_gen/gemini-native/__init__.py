"""Gemini native ``generateContent`` image generation backend (Nano Banana / Gemini Image).

Calls ``POST {base_url}/models/{model}:generateContent`` with ``responseModalities: ["IMAGE"]``
and ``imageConfig: {aspectRatio, imageSize}``. Supports text-to-image, multi-reference editing
(up to 14 images), 1K/2K/4K output, and custom ratio or ``WIDTHxHEIGHT`` size mapping.

Config under ``image_gen.gemini_native`` (or ``image_gen.gemini-native``):
  - ``model`` (default ``gemini-nano-banana-3``)
  - ``base_url`` (fallback ``GEMINI_IMAGE_BASE_URL`` → Google AI Studio ``/v1beta``)
  - ``key_env`` (fallback ``GEMINI_IMAGE_KEY`` → ``GEMINI_API_KEY`` → ``GOOGLE_API_KEY``)
  - ``resolutions`` (default ``["1K", "2K", "4K"]``)
  - ``custom_size`` (default ``true``)
"""

from __future__ import annotations

import base64
import ipaddress
import logging
import math
import mimetypes
import re
import socket
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    normalize_reference_images,
    resolve_aspect_ratio,
    save_b64_image,
    success_response,
)
from agent.secret_scope import get_secret, get_secret_str
from hermes_cli.config import load_config

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-nano-banana-3"
DEFAULT_RESOLUTIONS = ("1K", "2K", "4K")
_MAX_REFERENCE_IMAGES = 14
_REQUEST_TIMEOUT = 180.0

MODELS: dict[str, dict[str, str]] = {
    "gemini-nano-banana-3": {
        "display": "Gemini Nano Banana 3",
        "speed": "Fast",
        "strengths": "Native 1K/2K/4K (up to 5440x3060 / 4096x4096), 21:9 ultrawide, rich styles & editing",
    },
    "gemini-nano-banana-2.1": {
        "display": "Gemini Nano Banana 2.1",
        "speed": "Fast",
        "strengths": "Fast image generation and reference-guided editing",
    },
    "gemini-3.1-flash-image-preview": {
        "display": "Gemini 3.1 Flash Image Preview",
        "speed": "Fast",
        "strengths": "Low-latency image generation and editing",
    },
    "gemini-3-pro-image-preview": {
        "display": "Gemini 3 Pro Image Preview",
        "speed": "Medium",
        "strengths": "High-detail Gemini image generation and editing",
    },
}

_SEMANTIC_RATIOS: dict[str, str] = {"landscape": "16:9", "square": "1:1", "portrait": "9:16"}
_GEMINI_RATIOS: dict[str, float] = {
    "1:1": 1.0, "2:3": 2 / 3, "3:2": 3 / 2, "3:4": 3 / 4, "4:3": 4 / 3,
    "4:5": 4 / 5, "5:4": 5 / 4, "9:16": 9 / 16, "16:9": 16 / 9, "21:9": 21 / 9,
}
_VALID_RESOLUTIONS = ("1K", "2K", "4K")
_SIZE_WXH_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")
_MIME_TO_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _section_config() -> dict[str, Any]:
    try:
        cfg = load_config()
    except (OSError, ValueError):
        return {}
    ig = cfg.get("image_gen") if isinstance(cfg, dict) else None
    if not isinstance(ig, dict):
        return {}
    for key in ("gemini_native", "gemini-native"):
        sub = ig.get(key)
        if isinstance(sub, dict):
            return sub
    return {}


def _resolve_endpoint() -> tuple[str, str]:
    sub = _section_config()
    base_url = (
        str(sub.get("base_url") or "").strip().rstrip("/")
        or get_secret_str("GEMINI_IMAGE_BASE_URL").strip().rstrip("/")
        or DEFAULT_BASE_URL
    )
    key_env = str(sub.get("key_env") or "").strip()
    api_key = (
        (get_secret(key_env) if key_env else None)
        or get_secret("GEMINI_IMAGE_KEY")
        or get_secret("GEMINI_API_KEY")
        or get_secret("GOOGLE_API_KEY")
        or ""
    )
    return base_url, api_key.strip()


def _configured_resolutions() -> tuple[str, ...]:
    raw = _section_config().get("resolutions")
    if raw is None:
        return DEFAULT_RESOLUTIONS
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in raw:
        tier = str(item or "").strip().upper()
        if tier in _VALID_RESOLUTIONS and tier not in seen:
            seen.append(tier)
    return tuple(seen)


def _custom_size_enabled() -> bool:
    val = _section_config().get("custom_size")
    return True if val is None else bool(val)


def _resolve_model(explicit: Optional[str] = None) -> str:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    env_model = get_secret_str("GEMINI_IMAGE_MODEL").strip()
    if env_model:
        return env_model
    sub_model = str(_section_config().get("model") or "").strip()
    if sub_model:
        return sub_model
    return DEFAULT_MODEL


def _nearest_ratio(w: int, h: int) -> str:
    target = w / h
    return min(_GEMINI_RATIOS, key=lambda r: abs(math.log(target / _GEMINI_RATIOS[r])))


def _tier_for_side(max_side: int, allowed: tuple[str, ...]) -> str:
    desired = "1K" if max_side <= 1536 else ("2K" if max_side <= 2880 else "4K")
    if desired in allowed:
        return desired
    return allowed[-1] if allowed else desired


def _resolve_image_config(
    aspect: str, resolution: Any, size: Any, allowed: tuple[str, ...], *, allow_custom_size: bool,
) -> tuple[str, str]:
    """Resolve ``(aspectRatio, imageSize)`` for Gemini's ``generationConfig.imageConfig``."""
    ratio = _SEMANTIC_RATIOS.get(aspect, "1:1")
    req_res = str(resolution or "").strip().upper()
    tier = req_res if (allowed and req_res in allowed) else (allowed[0] if allowed else "1K")
    if allow_custom_size and isinstance(size, str) and size.strip():
        cleaned = size.strip()
        if cleaned in _GEMINI_RATIOS:
            ratio = cleaned
        elif match := _SIZE_WXH_RE.match(cleaned):
            w, h = int(match.group(1)), int(match.group(2))
            if w >= 64 and h >= 64:
                ratio = _nearest_ratio(w, h)
                if not (req_res and req_res in allowed):
                    tier = _tier_for_side(max(w, h), allowed or DEFAULT_RESOLUTIONS)
    return ratio, tier


def _is_public_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _load_inline_part(ref: str) -> dict[str, Any]:
    ref = ref.strip()
    lower = ref.lower()
    if lower.startswith("data:"):
        header, _, b64 = ref.partition(",")
        mime = (header[5:].split(";", 1)[0] or "image/png").strip()
        return {"inlineData": {"mimeType": mime, "data": b64.strip()}}
    if lower.startswith(("http://", "https://")):
        if not _is_public_url(ref):
            raise ValueError(f"Blocked non-public reference image URL: {ref}")
        with httpx.Client(timeout=60.0, follow_redirects=False) as client:
            resp = client.get(ref)
        resp.raise_for_status()
        mime = (resp.headers.get("content-type") or "image/png").split(";", 1)[0].strip()
        return {"inlineData": {"mimeType": mime, "data": base64.b64encode(resp.content).decode("ascii")}}
    path = Path(ref)
    data = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode("ascii")}}


def _collect_sources(image_url: Optional[str], reference_image_urls: Optional[list[str]]) -> list[str]:
    refs: list[str] = []
    if isinstance(image_url, str) and image_url.strip():
        refs.append(image_url.strip())
    if reference_image_urls:
        refs.extend(normalize_reference_images(reference_image_urls) or [])
    return list(dict.fromkeys(refs))[:_MAX_REFERENCE_IMAGES]


def _extract_image_part(payload: dict[str, Any]) -> tuple[Optional[str], str]:
    candidates = payload.get("candidates") or []
    for cand in candidates:
        parts = ((cand.get("content") or {}).get("parts") or []) if isinstance(cand, dict) else []
        for part in parts:
            if not isinstance(part, dict):
                continue
            idata = part.get("inlineData") or part.get("inline_data")
            if isinstance(idata, dict) and idata.get("data"):
                mime = str(idata.get("mimeType") or idata.get("mime_type") or "image/png").lower()
                return str(idata["data"]), _MIME_TO_EXT.get(mime, "png")
    return None, "png"


class GeminiNativeImageGenProvider(ImageGenProvider):
    """Gemini native ``generateContent`` image generation backend."""

    @property
    def name(self) -> str:
        return "gemini-native"

    @property
    def display_name(self) -> str:
        return "Gemini Native"

    def is_available(self) -> bool:
        return bool(_resolve_endpoint()[1])

    def default_model(self) -> Optional[str]:
        return _resolve_model()

    def list_models(self) -> list[dict[str, Any]]:
        return [{"id": mid, **meta} for mid, meta in MODELS.items()]

    def capabilities(self) -> dict[str, Any]:
        caps: dict[str, Any] = {"modalities": ["text", "image"], "max_reference_images": _MAX_REFERENCE_IMAGES}
        controls: list[str] = []
        resolutions = _configured_resolutions()
        if resolutions:
            controls.append("resolution")
            caps["resolutions"] = list(resolutions)
        if _custom_size_enabled():
            controls.append("size")
        if controls:
            caps["creative_controls"] = controls
        return caps

    def generate(
        self, prompt: str, aspect_ratio: str = DEFAULT_ASPECT_RATIO, *,
        model: Optional[str] = None, image_url: Optional[str] = None,
        reference_image_urls: Optional[list[str]] = None, **kwargs: Any,
    ) -> dict[str, Any]:
        prompt = (prompt or "").strip()
        aspect = resolve_aspect_ratio(aspect_ratio)
        if not prompt:
            return error_response(
                error="Prompt is required and must be a non-empty string",
                provider="gemini-native", aspect_ratio=aspect, error_type="invalid_input",
            )
        base_url, api_key = _resolve_endpoint()
        if not api_key:
            return error_response(
                error="GEMINI_IMAGE_KEY not set (or the variable named by image_gen.gemini_native.key_env is empty).",
                provider="gemini-native", aspect_ratio=aspect, error_type="auth_required",
            )
        model_id = _resolve_model(model)
        allowed_res = _configured_resolutions()
        ratio, image_size = _resolve_image_config(
            aspect, kwargs.get("resolution"), kwargs.get("size"), allowed_res,
            allow_custom_size=_custom_size_enabled(),
        )
        sources = _collect_sources(image_url, reference_image_urls)
        is_edit = bool(sources)
        parts: list[dict[str, Any]] = []
        for ref in sources:
            try:
                parts.append(_load_inline_part(ref))
            except (OSError, ValueError, httpx.HTTPError) as exc:
                return error_response(
                    error=f"Could not load reference image: {exc}", provider="gemini-native",
                    model=model_id, prompt=prompt, aspect_ratio=aspect, error_type="io_error",
                )
        parts.append({"text": prompt})

        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {"aspectRatio": ratio, "imageSize": image_size},
            },
        }
        url = f"{base_url}/models/{model_id}:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        if urlparse(base_url).hostname != "generativelanguage.googleapis.com":
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            with httpx.Client(timeout=_REQUEST_TIMEOUT) as client:
                resp = client.post(url, headers=headers, json=body)
            resp.raise_for_status()
            payload = resp.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:300]
            return error_response(
                error=f"Gemini native image generation failed (HTTP {exc.response.status_code}): {detail}",
                provider="gemini-native", model=model_id, prompt=prompt, aspect_ratio=aspect, error_type="api_error",
            )
        except Exception as exc:
            logger.debug("Gemini native image generation failed", exc_info=True)
            return error_response(
                error=f"Gemini native image generation failed: {exc}", provider="gemini-native",
                model=model_id, prompt=prompt, aspect_ratio=aspect, error_type="api_error",
            )

        b64_data, ext = _extract_image_part(payload)
        if not b64_data:
            return error_response(
                error="Gemini native returned no image data", provider="gemini-native",
                model=model_id, prompt=prompt, aspect_ratio=aspect, error_type="empty_response",
            )
        try:
            saved = save_b64_image(b64_data, prefix=f"gemini_{model_id}", extension=ext)
        except (OSError, ValueError) as exc:
            return error_response(
                error=f"Failed to save generated image: {exc}", provider="gemini-native",
                model=model_id, prompt=prompt, aspect_ratio=aspect, error_type="io_error",
            )
        return success_response(
            image=str(saved), model=model_id, prompt=prompt, aspect_ratio=aspect,
            provider="gemini-native", modality="image" if is_edit else "text",
            extra={"aspect_ratio_sent": ratio, "resolution": image_size},
        )


def register(ctx) -> None:
    """Plugin entry point — register ``GeminiNativeImageGenProvider``."""
    ctx.register_image_gen_provider(GeminiNativeImageGenProvider())
