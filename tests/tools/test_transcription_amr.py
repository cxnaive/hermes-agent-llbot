"""OneBot AMR voice notes reach STT as decoded audio, even from old .ogg cache files."""

import wave
from pathlib import Path
from unittest.mock import patch

import pytest

from speech.transcription import audio as transcription_audio, transcriber as transcription_tools


@pytest.mark.parametrize("header,suffix", [(b"#!AMR\n", ".amr"), (b"#!AMR-WB\n", ".awb"),
                                           (b"#!AMR\n", ".ogg")])
def test_amr_is_decoded_before_provider_and_temp_audio_is_removed(tmp_path, header, suffix):
    source = tmp_path / f"voice{suffix}"
    source.write_bytes(header + b"fake AMR frames")
    neighbor = tmp_path / "voice.wav"
    neighbor.write_bytes(b"keep neighboring file")
    converted = []

    def encode(command, **kwargs):
        assert command[command.index("-i") + 1] == str(source)
        path = Path(command[-1])
        converted.append(path)
        with wave.open(str(path), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b"\0\0" * 160)

    def dispatch(path, *args):
        assert Path(path).suffix == ".wav"
        assert Path(path).read_bytes().startswith(b"RIFF")
        return {"success": True, "transcript": "test", "provider": "fish-audio"}

    with patch.object(transcription_audio, "_find_ffmpeg_binary", return_value="ffmpeg"), \
         patch.object(transcription_audio, "_run_quiet", side_effect=encode), \
         patch.object(transcription_tools, "_dispatch_stt_provider", side_effect=dispatch), \
         patch.object(transcription_tools, "_load_stt_config", return_value={
             "enabled": True, "provider": "fish-audio"}), \
         patch.object(transcription_tools, "_get_provider", return_value="fish-audio"):
        result = transcription_tools.transcribe_audio(str(source), source="gateway")
    assert result["success"]
    assert source.read_bytes().startswith(header)
    assert neighbor.read_bytes() == b"keep neighboring file"
    assert converted and all(not path.exists() and not path.parent.exists() for path in converted)


def test_local_fallback_decodes_amr_before_recognizer(tmp_path):
    source = tmp_path / "voice.amr"
    source.write_bytes(b"#!AMR\n" + b"fake AMR frames")
    converted = []

    def encode(command, **kwargs):
        path = Path(command[-1])
        converted.append(path)
        with wave.open(str(path), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b"\0\0" * 160)

    def recognize(path, model):
        assert Path(path).suffix == ".wav"
        return {"success": True, "transcript": "recovered", "provider": "local"}

    with patch.object(transcription_audio, "_find_ffmpeg_binary", return_value="ffmpeg"), \
         patch.object(transcription_audio, "_run_quiet", side_effect=encode), \
         patch.object(transcription_tools, "_HAS_FASTER_WHISPER", True), \
         patch.object(transcription_tools, "_load_stt_config", return_value={"local": {"model": "base"}}), \
         patch.object(transcription_tools, "_transcribe_local", side_effect=recognize):
        result = transcription_tools.transcribe_audio_local_fallback(str(source))
    assert result["success"]
    assert source.read_bytes().startswith(b"#!AMR\n")
    assert converted and all(not path.exists() and not path.parent.exists() for path in converted)


def test_amr_without_ffmpeg_reports_decoder_dependency(tmp_path):
    source = tmp_path / "voice.ogg"
    source.write_bytes(b"#!AMR\n" + b"fake AMR frames")
    with patch.object(transcription_audio, "_find_ffmpeg_binary", return_value=None):
        result = transcription_tools.transcribe_audio(str(source), source="gateway")
    assert result["success"] is False
    assert "ffmpeg" in result["error"]
