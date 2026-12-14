"""Tests for proactive large-image JPEG compression under ``vision.max_base64_bytes``."""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import hermes_yaml as yaml
from agent import image_routing
from tools import vision_tools
from tools.vision_tools_history_budget import resolve_max_base64_bytes


def _write_noisy_png(path: Path, size: tuple[int, int] = (512, 512)) -> Path:
    """Create a real high-entropy PNG large enough to exceed a 100 KB base64 cap."""
    Image = pytest.importorskip("PIL.Image")
    rng = random.Random(42)
    raw_pixels = rng.randbytes(size[0] * size[1] * 3)
    img = Image.frombytes("RGB", size, raw_pixels)
    img.save(path, format="PNG")
    return path


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    yield tmp_path


class TestProactiveBase64Limit:
    def test_resolve_max_base64_bytes_defaults_none_and_clamps(self, tmp_path: Path):
        assert resolve_max_base64_bytes() is None

        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"vision": {"max_base64_bytes": 1_572_864}}))
        assert resolve_max_base64_bytes() == 1_572_864

        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"vision": {"max_base64_bytes": 1024}}))
        assert resolve_max_base64_bytes() == 64 * 1024

        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"vision": {"max_base64_bytes": True}}))
        assert resolve_max_base64_bytes() is None

    def test_file_to_data_url_compresses_oversized_png_only_when_configured(self, tmp_path: Path):
        img = _write_noisy_png(tmp_path / "big.png")
        assert img.stat().st_size > 200_000

        # Unset: preserves original PNG bytes verbatim
        raw_url = image_routing._file_to_data_url(img)
        assert raw_url is not None and raw_url.startswith("data:image/png;base64,")
        assert len(raw_url) > 250_000

        # Configured 128 KB cap: proactively re-encodes as JPEG within budget
        cap = 128 * 1024
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"vision": {"max_base64_bytes": cap}}))
        compressed_url = image_routing._file_to_data_url(img)
        assert compressed_url is not None
        assert compressed_url.startswith("data:image/jpeg;base64,")
        assert len(compressed_url) <= cap

    def test_vision_analyze_tool_proactively_compresses_before_aux_call(self, tmp_path: Path):
        img = _write_noisy_png(tmp_path / "aux_big.png")
        cap = 128 * 1024
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"vision": {"max_base64_bytes": cap}}))

        captured_urls: list[str] = []

        async def _fake_call(**kwargs):
            data_url = kwargs["messages"][0]["content"][1]["image_url"]["url"]
            captured_urls.append(data_url)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="A noisy test pattern."))]
            )

        with (
            patch.object(vision_tools, "async_call_llm", AsyncMock(side_effect=_fake_call)),
            patch.object(vision_tools, "extract_content_or_reasoning", lambda resp: resp.choices[0].message.content),
        ):
            raw_res = asyncio.run(vision_tools.vision_analyze_tool(str(img), "describe"))
        parsed = json.loads(raw_res)
        assert parsed["success"] is True
        assert len(captured_urls) == 1
        assert captured_urls[0].startswith("data:image/jpeg;base64,")
        assert len(captured_urls[0]) <= cap

    def test_native_mode_overrides_explicit_auxiliary_vision(self):
        cfg = {
            "agent": {"image_input_mode": "native"},
            "model": {"supports_vision": True},
            "auxiliary": {"vision": {"provider": "custom:cxmiao-openai", "model": "deepseek-flash"}},
        }
        assert image_routing.decide_image_input_mode("custom", "deepseek-flash", cfg) == "native"
