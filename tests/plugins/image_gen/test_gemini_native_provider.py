"""Tests for the bundled ``gemini-native`` image_gen plugin and multi-model routing."""

from __future__ import annotations

import base64
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import hermes_yaml as yaml
import plugins.image_gen.openai as openai_plugin
from agent import image_gen_registry
from tools.image_generation_tool import _build_dynamic_image_schema
from tools.registry import registry

gemini_plugin = importlib.import_module("plugins.image_gen.gemini-native")

# 1×1 transparent PNG and minimal JPEG bytes for save_b64_image()
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c6300010000000500010d0a2db40000000049454e44"
    "ae426082"
)
_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _fake_gemini_response(data: bytes = _JPEG_BYTES, mime: str = "image/jpeg") -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "candidates": [{
            "content": {
                "parts": [{"inlineData": {"mimeType": mime, "data": _b64(data)}}]
            }
        }]
    }
    return resp


def _patch_httpx_post(resp: MagicMock):
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.post.return_value = resp
    return patch.object(gemini_plugin.httpx, "Client", return_value=client), client


@pytest.fixture(autouse=True)
def _isolated_hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for var in (
        "GEMINI_IMAGE_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_IMAGE_BASE_URL",
        "GEMINI_IMAGE_MODEL", "OPENAI_API_KEY", "OPENAI_IMAGE_KEY", "OPENAI_BASE_URL",
        "OPENAI_IMAGE_MODEL", "FAL_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    yield tmp_path


class TestAvailabilityAndConfig:
    def test_unavailable_without_key_and_available_with_key_env(self, tmp_path, monkeypatch):
        provider = gemini_plugin.GeminiNativeImageGenProvider()
        assert provider.is_available() is False

        monkeypatch.setenv("MY_GEMINI_IMG_TOKEN", "secret-token")
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({
            "image_gen": {
                "gemini_native": {
                    "base_url": "https://relay.example/v1beta/",
                    "key_env": "MY_GEMINI_IMG_TOKEN",
                }
            }
        }))
        assert provider.is_available() is True
        assert gemini_plugin._resolve_endpoint() == ("https://relay.example/v1beta", "secret-token")

    def test_capabilities_reflect_configured_resolutions_and_custom_size(self, tmp_path):
        provider = gemini_plugin.GeminiNativeImageGenProvider()
        assert provider.capabilities() == {
            "modalities": ["text", "image"],
            "max_reference_images": 14,
            "resolutions": ["1K", "2K", "4K"],
            "creative_controls": ["resolution", "size"],
        }
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({
            "image_gen": {"gemini_native": {"resolutions": ["1K", "2K"], "custom_size": False}}
        }))
        assert provider.capabilities() == {
            "modalities": ["text", "image"],
            "max_reference_images": 14,
            "resolutions": ["1K", "2K"],
            "creative_controls": ["resolution"],
        }


class TestGenerate:
    def test_text_to_image_payload_headers_and_jpeg_save(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GEMINI_IMAGE_KEY", "relay-key")
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({
            "image_gen": {
                "gemini_native": {
                    "model": "gemini-nano-banana-3",
                    "base_url": "https://relay.example/v1beta",
                    "key_env": "GEMINI_IMAGE_KEY",
                }
            }
        }))
        patcher, client = _patch_httpx_post(_fake_gemini_response(_JPEG_BYTES, "image/jpeg"))
        with patcher:
            result = gemini_plugin.GeminiNativeImageGenProvider().generate(
                "A sunlit Alpine meadow", aspect_ratio="landscape", resolution="4K",
            )

        assert result["success"] is True
        assert result["provider"] == "gemini-native"
        assert result["model"] == "gemini-nano-banana-3"
        assert result["aspect_ratio_sent"] == "16:9"
        assert result["resolution"] == "4K"
        saved = Path(result["image"])
        assert saved.exists() and saved.suffix == ".jpg"
        assert saved.read_bytes() == _JPEG_BYTES

        url = client.post.call_args.args[0]
        headers = client.post.call_args.kwargs["headers"]
        body = client.post.call_args.kwargs["json"]
        assert url == "https://relay.example/v1beta/models/gemini-nano-banana-3:generateContent"
        assert headers["x-goog-api-key"] == "relay-key"
        assert headers["Authorization"] == "Bearer relay-key"
        assert body["generationConfig"] == {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": "16:9", "imageSize": "4K"},
        }

    def test_google_ai_studio_omits_bearer_header(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "AIza-test")
        patcher, client = _patch_httpx_post(_fake_gemini_response(_PNG_BYTES, "image/png"))
        with patcher:
            result = gemini_plugin.GeminiNativeImageGenProvider().generate("A studio apple")

        assert result["success"] is True
        assert Path(result["image"]).suffix == ".png"
        headers = client.post.call_args.kwargs["headers"]
        assert headers["x-goog-api-key"] == "AIza-test"
        assert "Authorization" not in headers

    @pytest.mark.parametrize(
        ("size", "resolution", "expected_ratio", "expected_tier"),
        [
            ("21:9", "2K", "21:9", "2K"),
            ("3440x1440", None, "21:9", "4K"),
            ("1920x1080", None, "16:9", "2K"),
            ("4096x4096", None, "1:1", "4K"),
            ("1024x768", None, "4:3", "1K"),
            ("3440x1440", "1K", "21:9", "1K"),
        ],
    )
    def test_custom_size_maps_to_nearest_ratio_and_tier(
        self, monkeypatch, size, resolution, expected_ratio, expected_tier,
    ):
        monkeypatch.setenv("GEMINI_IMAGE_KEY", "relay-key")
        patcher, client = _patch_httpx_post(_fake_gemini_response())
        with patcher:
            result = gemini_plugin.GeminiNativeImageGenProvider().generate(
                "panoramic vista", aspect_ratio="square", resolution=resolution, size=size,
            )
        assert result["success"] is True
        img_cfg = client.post.call_args.kwargs["json"]["generationConfig"]["imageConfig"]
        assert img_cfg == {"aspectRatio": expected_ratio, "imageSize": expected_tier}

    def test_multi_reference_edit_sends_inline_data_parts(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GEMINI_IMAGE_KEY", "relay-key")
        local_img = tmp_path / "ref.png"
        local_img.write_bytes(_PNG_BYTES)
        data_uri = f"data:image/jpeg;base64,{_b64(_JPEG_BYTES)}"

        patcher, client = _patch_httpx_post(_fake_gemini_response())
        with patcher:
            result = gemini_plugin.GeminiNativeImageGenProvider().generate(
                "blend both scenes",
                image_url=str(local_img),
                reference_image_urls=[data_uri],
            )
        assert result["success"] is True
        assert result["modality"] == "image"
        parts = client.post.call_args.kwargs["json"]["contents"][0]["parts"]
        assert len(parts) == 3
        assert parts[0]["inlineData"]["mimeType"] == "image/png"
        assert parts[1]["inlineData"]["mimeType"] == "image/jpeg"
        assert parts[2] == {"text": "blend both scenes"}

    def test_http_error_surfaces_structured_error(self, monkeypatch):
        monkeypatch.setenv("GEMINI_IMAGE_KEY", "relay-key")
        req = httpx.Request("POST", "https://relay.example/v1beta/models/x:generateContent")
        bad_resp = httpx.Response(429, request=req, text="quota exceeded")
        err_resp = MagicMock()
        err_resp.raise_for_status.side_effect = httpx.HTTPStatusError("429", request=req, response=bad_resp)
        patcher, _ = _patch_httpx_post(err_resp)
        with patcher:
            result = gemini_plugin.GeminiNativeImageGenProvider().generate("a cat")
        assert result["success"] is False
        assert result["error_type"] == "api_error"
        assert "HTTP 429" in result["error"]


class TestSelectableMultiModelRouting:
    """End-to-end schema + dispatch contract for ``image_gen.selectable_models``."""

    @pytest.fixture
    def dual_providers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENAI_IMAGE_KEY", "openai-test-key")
        monkeypatch.setenv("GEMINI_IMAGE_KEY", "gemini-test-key")
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({
            "image_gen": {
                "provider": "openai",
                "model": "gpt-image-2.6-sunburst",
                "selectable_models": {
                    "gpt-image-2.6-sunburst": {
                        "provider": "openai",
                        "description": "Default precision GPT Image 2.6 model.",
                    },
                    "gemini-nano-banana-3": {
                        "provider": "gemini-native",
                        "description": "Fast Gemini Nano Banana 3 with native 4K and 21:9.",
                    },
                },
                "openai": {
                    "model": "gpt-image-2.6-sunburst",
                    "base_url": "https://relay.example/v1",
                    "key_env": "OPENAI_IMAGE_KEY",
                    "resolutions": ["1K", "2K", "4K"],
                    "custom_size": True,
                },
                "gemini_native": {
                    "model": "gemini-nano-banana-3",
                    "base_url": "https://relay.example/v1beta",
                    "key_env": "GEMINI_IMAGE_KEY",
                    "resolutions": ["1K", "2K", "4K"],
                    "custom_size": True,
                },
            }
        }))
        image_gen_registry._reset_for_tests()
        image_gen_registry.register_provider(openai_plugin.OpenAIImageGenProvider())
        image_gen_registry.register_provider(gemini_plugin.GeminiNativeImageGenProvider())
        try:
            yield
        finally:
            image_gen_registry._reset_for_tests()

    def test_dynamic_schema_advertises_model_enum_and_hides_when_only_one_available(
        self, dual_providers, monkeypatch,
    ):
        with patch("hermes_cli.plugins._ensure_plugins_discovered"):
            schema = _build_dynamic_image_schema()
            props = schema["parameters"]["properties"]
            assert props["model"]["enum"] == ["gpt-image-2.6-sunburst", "gemini-nano-banana-3"]
            assert props["model"]["default"] == "gpt-image-2.6-sunburst"
            assert "Gemini Nano Banana 3" in props["model"]["description"]
            assert "gemini-nano-banana-3" in schema["description"]

            # Remove Gemini key -> only one provider remains available -> hide `model` param
            monkeypatch.delenv("GEMINI_IMAGE_KEY", raising=False)
            single_schema = _build_dynamic_image_schema()
            assert "model" not in single_schema["parameters"]["properties"]

    def test_dispatch_defaults_to_openai_and_routes_explicit_gemini_model(self, dual_providers):
        fake_openai_client = MagicMock()
        fake_openai_client.images.generate.return_value = SimpleNamespace(
            data=[SimpleNamespace(b64_json=_b64(_PNG_BYTES), url=None, revised_prompt=None)]
        )
        fake_openai_mod = MagicMock()
        fake_openai_mod.OpenAI.return_value = fake_openai_client

        gemini_patcher, gemini_client = _patch_httpx_post(_fake_gemini_response(_JPEG_BYTES, "image/jpeg"))

        with (
            patch("hermes_cli.plugins._ensure_plugins_discovered"),
            patch.dict("sys.modules", {"openai": fake_openai_mod}),
            gemini_patcher,
        ):
            # 1. Default call (no `model`) -> OpenAI gpt-image-2.6-sunburst
            default_res = json.loads(registry.dispatch("image_generate", {"prompt": "a harbor"}))
            assert default_res["success"] is True
            assert default_res["provider"] == "openai"
            assert default_res["model"] == "gpt-image-2.6-sunburst"
            assert fake_openai_client.images.generate.call_args.kwargs["model"] == "gpt-image-2.6-sunburst"
            assert gemini_client.post.call_count == 0

            # 2. Explicit `model: "gemini-nano-banana-3"` -> Gemini Native
            gemini_res = json.loads(registry.dispatch("image_generate", {
                "prompt": "cyberpunk rain alley",
                "model": "gemini-nano-banana-3",
                "aspect_ratio": "landscape",
                "resolution": "2K",
            }))
            assert gemini_res["success"] is True
            assert gemini_res["provider"] == "gemini-native"
            assert gemini_res["model"] == "gemini-nano-banana-3"
            assert gemini_res["resolution"] == "2K"
            assert gemini_client.post.call_count == 1

            # 3. Unknown model returns clear invalid_argument error
            bad_res = json.loads(registry.dispatch("image_generate", {
                "prompt": "test",
                "model": "nonexistent-model",
            }))
            assert bad_res["success"] is False
            assert bad_res["error_type"] == "invalid_argument"
            assert "gemini-nano-banana-3" in bad_res["error"]
