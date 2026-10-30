"""Fish Audio file transcription via the native multipart REST endpoint."""

from pathlib import Path

import httpx


def transcribe_file(file_path, *, api_key, api_url, model, language, timeout):
    provider = 'fish-audio'
    if not api_key:
        return {'success': False, 'transcript': '', 'provider': provider,
                'error': 'Fish Audio API Key is missing.'}
    if model not in ('transcribe-1-pro', 'transcribe-1'):
        return {'success': False, 'transcript': '', 'provider': provider,
                'error': f'Unsupported Fish Audio transcription model: {model}'}
    audio = Path(file_path)
    data = {'ignore_timestamps': 'true'}
    if model == 'transcribe-1-pro':
        data.update(diarize='false', tag_audio_events='false')
    if language:
        data['language'] = language.split('-', 1)[0].lower()
    try:
        with audio.open('rb') as stream:
            response = httpx.post(
                str(api_url).rstrip('/') + '/v1/asr',
                headers={'Authorization': 'Bearer ' + api_key, 'model': model},
                files={'audio': (audio.name, stream)}, data=data,
                timeout=float(timeout), follow_redirects=False,
            )
        if response.status_code != 200:
            detail = response.text[:800].replace(api_key, '<redacted>')
            return {'success': False, 'transcript': '', 'provider': provider,
                    'error': f'Fish Audio HTTP {response.status_code}: {detail}'}
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get('text'), str):
            raise ValueError('Fish Audio returned no transcript text')
        return {'success': True, 'transcript': payload['text'], 'provider': provider}
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return {'success': False, 'transcript': '', 'provider': provider,
                'error': f'Fish Audio transcription failed: {str(exc).replace(api_key, "<redacted>")}'}
