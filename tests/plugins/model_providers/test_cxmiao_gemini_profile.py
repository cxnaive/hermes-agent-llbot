"""Native Gemini requests use the configured profile's endpoint and credential."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest
import hermes_yaml as yaml


@pytest.fixture
def native_endpoint():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            seen.append((self.path, self.headers.get('x-goog-api-key'), body))
            responses = [p['functionResponse'] for c in body.get('contents', [])
                         for p in c.get('parts', []) if 'functionResponse' in p]
            parts = [{'text': 'Both results received.'}] if responses else [
                {'functionCall': {'id': 'call-a', 'name': 'describe_image',
                                  'args': {'image_url': '/tmp/a.png'}},
                 'thoughtSignature': 'signature-a'},
                {'functionCall': {'id': 'call-b', 'name': 'describe_image',
                                  'args': {'image_url': '/tmp/b.png'}},
                 'thoughtSignature': 'signature-b'},
            ]
            payload = {'candidates': [{'content': {'role': 'model', 'parts': parts},
                                       'finishReason': 'STOP'}],
                       'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5,
                                         'totalTokenCount': 15}}
            streaming = ':streamGenerateContent' in self.path
            raw = ('data: ' + json.dumps(payload) + '\n\n').encode() if streaming else json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', seen
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


def make_home(path, endpoint, key):
    path.mkdir()
    (path / '.env').write_text('ANTHROPIC_API_KEY=' + key + '\n')
    (path / 'config.yaml').write_text(yaml.safe_dump({
        'model': {'provider': 'cxmiao-gemini', 'default': 'gemini-4-argon',
                  'base_url': endpoint, 'key_env': 'ANTHROPIC_API_KEY', 'streaming': True},
        'plugins': {'enabled': []},
    }))
    return path


@contextmanager
def profile_scope(home, key):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from agent.secret_scope import (set_secret_scope, reset_secret_scope,
                                    set_multiplex_context, reset_multiplex_context)
    home_token = set_hermes_home_override(home)
    secret_token = set_secret_scope({'ANTHROPIC_API_KEY': key}, profile_home=str(home))
    multiplex_token = set_multiplex_context(True)
    try:
        yield
    finally:
        reset_multiplex_context(multiplex_token)
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


def test_native_stream_tool_roundtrip_preserves_a_b_a_profile_scope(tmp_path, monkeypatch, native_endpoint):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from plugins.model_providers.google.native_adapter import GeminiNativeClient
    from agent.turn_api_call import _should_stream
    from run_agent import AIAgent

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'launch'))
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'wrong-launch-key')
    endpoint, seen = native_endpoint
    a = make_home(tmp_path / 'a', endpoint + '/a/v1beta', 'key-a')
    b = make_home(tmp_path / 'b', endpoint + '/b/v1beta', 'key-b')
    tools = [{'type': 'function', 'function': {
        'name': 'describe_image', 'description': 'Describe one image',
        'parameters': {'type': 'object', 'properties': {'image_url': {'type': 'string'}},
                       'required': ['image_url']}}}]
    for home, key in [(a, 'key-a'), (b, 'key-b'), (a, 'key-a')]:
        with profile_scope(home, key):
            runtime = resolve_runtime_provider(requested='cxmiao-gemini')
            agent = AIAgent(provider=runtime['provider'], api_key=runtime['api_key'],
                            base_url=runtime['base_url'], model='gemini-4-argon',
                            quiet_mode=True, skip_memory=True, skip_context_files=True,
                            reasoning_config={'enabled': True, 'effort': 'high'})
            try:
                assert isinstance(agent.client, GeminiNativeClient) and _should_stream(agent)
                messages = [{'role': 'user', 'content': 'Describe both images.'}]
                first = agent._interruptible_streaming_api_call(agent._build_api_kwargs(messages, tools))
                calls = first.choices[0].message.tool_calls
                assert {json.loads(c.function.arguments)['image_url'] for c in calls} == {'/tmp/a.png', '/tmp/b.png'}
                assert len({c.id for c in calls}) == 2
                messages.append(agent._build_assistant_message(first.choices[0].message, 'tool_calls'))
                messages.extend({'role': 'tool', 'tool_call_id': c.id, 'name': c.function.name,
                                 'content': 'description for ' + c.id} for c in calls)
                final = agent._interruptible_streaming_api_call(agent._build_api_kwargs(messages, tools))
                assert final.choices[0].message.content == 'Both results received.'
                for path, auth, body in seen[-2:]:
                    assert path.startswith('/' + home.name + '/v1beta/models/gemini-4-argon:streamGenerateContent')
                    assert auth == key and 'messages' not in body
                    assert body['generationConfig']['thinkingConfig']['thinkingLevel'] == 'high'
                parts = [p for c in seen[-1][2]['contents'] for p in c.get('parts', [])]
                replayed = {p['functionCall']['id']: p['thoughtSignature'] for p in parts if 'functionCall' in p}
                assert replayed == {'call-a': 'signature-a', 'call-b': 'signature-b'}
                assert {p['functionResponse']['id'] for p in parts if 'functionResponse' in p} == set(replayed)
            finally:
                agent.close()


def test_auxiliary_client_uses_native_async_wire(tmp_path, monkeypatch, native_endpoint):
    from agent.auxiliary_client import resolve_provider_client
    from plugins.model_providers.google.native_adapter import AsyncGeminiNativeClient

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'launch'))
    endpoint, seen = native_endpoint
    home = make_home(tmp_path / 'a', endpoint + '/a/v1beta', 'key-a')
    with profile_scope(home, 'key-a'):
        client, model = resolve_provider_client('cxmiao-gemini', model='gemini-4-argon',
                                               explicit_base_url=endpoint + '/a/v1beta', async_mode=True)
        assert isinstance(client, AsyncGeminiNativeClient)
        async def request():
            try:
                return await client.chat.completions.create(model=model, messages=[{'role': 'user', 'content': 'hi'}])
            finally:
                await client.close()
        response = asyncio.run(request())
        assert len(response.choices[0].message.tool_calls) == 2
        path, auth, body = seen[-1]
        assert path == '/a/v1beta/models/gemini-4-argon:generateContent'
        assert auth == 'key-a' and 'contents' in body and 'messages' not in body
