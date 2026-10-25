# cxmiao Gemini

Model provider `cxmiao-gemini` uses Hermes' native Gemini client and the configured endpoint's
`generateContent` / `streamGenerateContent` methods. It registers through
`ProviderProfile.create_client()` and reuses the built-in Gemini profile's thinking translation.
It does not convert requests to OpenAI Chat Completions.

```yaml
model:
  default: gemini-4-argon
  provider: cxmiao-gemini
  base_url: https://api.cxmiao.online/v1beta
  key_env: ANTHROPIC_API_KEY
  streaming: true
  context_length: 500000
agent:
  reasoning_effort: high
```

The existing `ANTHROPIC_API_KEY` credential is read from the active profile's `.env` or secret
scope. Its historical variable name does not select the protocol. Requests authenticate with
`x-goog-api-key`; secrets are not stored in the plugin or the YAML example.

Hermes internally uses the `chat_completions` transport's message representation while the
provider's client sends Gemini native requests. This is also how the built-in Gemini provider
works. The configured model ID is forwarded unchanged, and tool-call IDs and thought signatures
are handled by the native client. The endpoint must provide a correct native Gemini stream.

Auxiliary tasks can remain explicitly pinned to `custom:cxmiao-openai` / `deepseek-flash`.

Validation from the Hermes checkout:

```bash
scripts/run_tests.sh tests/plugins/model_providers/test_cxmiao_gemini_profile.py -q
```
