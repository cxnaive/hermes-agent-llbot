"""Use Hermes' native Gemini client for the cxmiao endpoint."""

from typing import Any

from providers import get_provider_profile, register_provider
from providers.base import OMIT_TEMPERATURE, ProviderProfile


class CxmiaoGeminiProfile(ProviderProfile):
    def create_client(self, **client_kwargs: Any) -> Any:
        from plugins.model_providers.google.native_adapter import GeminiNativeClient

        allowed = {"api_key", "base_url", "default_headers", "timeout", "http_client"}
        kwargs = {k: v for k, v in client_kwargs.items() if k in allowed}
        return GeminiNativeClient(**kwargs)

    def build_extra_body(self, **context: Any) -> dict[str, Any]:
        # Keep thinking-level translation aligned with Hermes' built-in Gemini provider.
        return get_provider_profile("gemini").build_extra_body(**context)


register_provider(CxmiaoGeminiProfile(
    name="cxmiao-gemini",
    display_name="cxmiao Gemini (native)",
    description="Gemini native generateContent and streamGenerateContent through cxmiao",
    api_mode="chat_completions",
    env_vars=("ANTHROPIC_API_KEY",),
    base_url="https://api.cxmiao.online/v1beta",
    supports_streaming=True,
    supports_vision=True,
    supports_health_check=False,
    supports_model_listing=False,
    fixed_temperature=OMIT_TEMPERATURE,
    fallback_models=("gemini-4-argon",),
    default_aux_model="gemini-4-argon",
))
