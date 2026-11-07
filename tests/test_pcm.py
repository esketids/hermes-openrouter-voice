"""PCM speech output for models that reject mp3.

The plugin asks for mp3 by default. A PCM-only model (the Gemini TTS family) is configured with
tts.openrouter.response_format: pcm, and its raw signed 16-bit little-endian mono response is
converted to mp3 before anything is written. These tests cover the setting resolution, the
validation that must happen before a billable request, the ffmpeg conversion itself, and both
provider entrypoints.
"""

from __future__ import annotations

import importlib.util
import json
import math
import pathlib
import struct
import subprocess
import sys
import types

import pytest

_HERE = pathlib.Path(__file__).resolve().parent
_PLUGIN = _HERE.parent


def _load(name: str):
    module_name = f"hermes_openrouter_voice_{name}"
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(module_name, _PLUGIN / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


common = _load("common")


def _core():
    return _load("tts_core")


def _write_config(tmp_path: pathlib.Path, body: str) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return str(path)


def _pcm(rate: int, seconds: float, frequency: int = 220) -> bytes:
    count = max(1, int(rate * seconds))
    samples = [
        int(9000 * math.sin(2 * math.pi * frequency * index / rate))
        for index in range(count)
    ]
    return struct.pack("<%dh" % count, *samples)


def _fake_settings(monkeypatch, core, **overrides):
    settings = {
        "model": "deepgram/aura-2",
        "voice": "aura-2-thalia-en",
        "base_url": "https://example.invalid/v1",
        "speed": 1.0,
        "volume": 1.0,
        "response_format": "mp3",
        "pcm_sample_rate": 24000,
        "api_key": "test-key",
    }
    settings.update(overrides)
    monkeypatch.setattr(core, "resolve_tts_settings", lambda explicit="": dict(settings))
    return settings


def _fake_synthesis(monkeypatch, core, audio: bytes, calls: dict):
    def fake(text, *, model, voice, speed, base_url, key, instructions="", response_format="mp3"):
        calls.update({
            "text": text,
            "model": model,
            "voice": voice,
            "speed": speed,
            "response_format": response_format,
        })
        return audio

    monkeypatch.setattr(core, "synthesize_request", fake)


def _ffmpeg_and_probe():
    ffmpeg = common.ffmpeg_path()
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    ffprobe = pathlib.Path(ffmpeg).with_name("ffprobe")
    if not ffprobe.exists():
        pytest.skip("ffprobe is not installed next to ffmpeg")
    encoders = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True
    )
    if "libmp3lame" not in encoders.stdout:
        pytest.skip("ffmpeg has no libmp3lame encoder")
    return ffmpeg, str(ffprobe)


def _probe(ffprobe: str, path: pathlib.Path):
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_rate,channels:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    return data["streams"][0], float(data["format"]["duration"])


def _pcm_config(tmp_path: pathlib.Path, *, model: str = "google/gemini-3.8-flash-tts",
                voice: str = "Puck", rate: str = "24000", speed: str = "1.0") -> str:
    return _write_config(tmp_path, (
        "tts:\n"
        "  openrouter:\n"
        f"    model: {model}\n"
        f"    voice: {voice}\n"
        f"    speed: {speed}\n"
        "    volume: 1.0\n"
        "    response_format: pcm\n"
        f"    pcm_sample_rate: {rate}\n"
    ))


class TestSettings:
    def test_defaults_stay_mp3(self, tmp_path):
        config = _write_config(tmp_path, "tts:\n  openrouter:\n    model: deepgram/aura-2\n")
        settings = common.resolve_tts_settings(config)
        assert settings["response_format"] == "mp3"
        assert settings["pcm_sample_rate"] == 24000

    def test_reads_the_pcm_contract(self, tmp_path):
        config = _pcm_config(tmp_path, rate="16000")
        settings = common.resolve_tts_settings(config)
        assert settings["response_format"] == "pcm"
        assert settings["pcm_sample_rate"] == 16000
        assert settings["model"] == "google/gemini-3.8-flash-tts"
        assert settings["voice"] == "Puck"

    def test_normalises_case_and_whitespace(self, tmp_path):
        config = _write_config(
            tmp_path, 'tts:\n  openrouter:\n    response_format: " PCM "\n'
        )
        assert common.resolve_tts_settings(config)["response_format"] == "pcm"


class TestValidation:
    @pytest.mark.parametrize("value", ["mp3", "PCM", " pcm ", "Mp3"])
    def test_accepts_supported_formats(self, value):
        assert common.validate_response_format(value) == value.strip().lower()

    @pytest.mark.parametrize("value", [None, "", "wav", "mp4", 1, False])
    def test_rejects_other_formats(self, value):
        with pytest.raises(ValueError, match="response_format"):
            common.validate_response_format(value)

    @pytest.mark.parametrize("value", [8000, 16000, 24000, 192000])
    def test_accepts_usable_sample_rates(self, value):
        assert common.validate_pcm_sample_rate(value) == value

    @pytest.mark.parametrize("value", [True, False, "24000", 24000.0, 7999, 192001])
    def test_rejects_bad_sample_rates(self, value):
        with pytest.raises(ValueError, match="pcm_sample_rate"):
            common.validate_pcm_sample_rate(value)


class TestRequestBody:
    def test_default_request_is_mp3(self, monkeypatch):
        captured = {}

        def fake_request(url, data, headers, timeout=180):
            captured.update(json.loads(data))
            return b"audio"

        monkeypatch.setattr(common, "_request", fake_request)
        common.synthesize_request(
            "hi", model="deepgram/aura-2", voice="aura-2-thalia-en", speed=None,
            base_url="https://example.invalid/v1", key="test-key",
        )
        assert captured["response_format"] == "mp3"

    def test_pcm_reaches_the_request_body(self, monkeypatch):
        captured = {}

        def fake_request(url, data, headers, timeout=180):
            captured.update(json.loads(data))
            return b"audio"

        monkeypatch.setattr(common, "_request", fake_request)
        common.synthesize_request(
            "hi", model="google/gemini-3.8-flash-tts", voice="Puck", speed=None,
            base_url="https://example.invalid/v1", key="test-key", response_format="pcm",
        )
        assert captured["response_format"] == "pcm"

    def test_invalid_format_never_reaches_the_endpoint(self, monkeypatch):
        calls = []
        monkeypatch.setattr(common, "_request", lambda *a, **k: calls.append(1) or b"audio")
        with pytest.raises(ValueError, match="response_format"):
            common.synthesize_request(
                "hi", model="deepgram/aura-2", voice="aura-2-thalia-en", speed=None,
                base_url="https://example.invalid/v1", key="test-key", response_format="wav",
            )
        assert calls == []


class TestConversion:
    def test_empty_pcm_is_rejected(self):
        with pytest.raises(RuntimeError, match="no audio"):
            common.pcm16le_to_mp3(b"", sample_rate=24000, ffmpeg="/fake/ffmpeg")

    def test_odd_byte_count_is_rejected(self):
        with pytest.raises(RuntimeError, match="incomplete 16-bit sample"):
            common.pcm16le_to_mp3(b"\x00", sample_rate=24000, ffmpeg="/fake/ffmpeg")

    def test_bad_sample_rate_is_rejected(self):
        with pytest.raises(ValueError, match="pcm_sample_rate"):
            common.pcm16le_to_mp3(b"\x00\x00", sample_rate=True, ffmpeg="/fake/ffmpeg")

    def test_missing_ffmpeg_is_rejected(self, monkeypatch):
        monkeypatch.setattr(common, "ffmpeg_path", lambda: None)
        with pytest.raises(RuntimeError, match="requires ffmpeg"):
            common.pcm16le_to_mp3(b"\x00\x00", sample_rate=24000)

    def test_conversion_failure_reports_stderr(self, monkeypatch):
        class Failed:
            returncode = 1
            stdout = b""
            stderr = b"encoder exploded"

        monkeypatch.setattr(common.subprocess, "run", lambda *a, **k: Failed())
        with pytest.raises(RuntimeError, match="conversion failed: encoder exploded"):
            common.pcm16le_to_mp3(b"\x00\x00", sample_rate=24000, ffmpeg="/fake/ffmpeg")

    def test_timeout_is_a_clear_failure(self, monkeypatch):
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=180)

        monkeypatch.setattr(common.subprocess, "run", timeout)
        with pytest.raises(RuntimeError, match="could not complete"):
            common.pcm16le_to_mp3(b"\x00\x00", sample_rate=24000, ffmpeg="/fake/ffmpeg")

    @pytest.mark.parametrize("rate", [16000, 24000])
    def test_real_pcm_becomes_a_playable_mp3(self, rate, tmp_path):
        ffmpeg, ffprobe = _ffmpeg_and_probe()
        mp3 = common.pcm16le_to_mp3(_pcm(rate, 0.5), sample_rate=rate, ffmpeg=ffmpeg)
        assert mp3

        target = tmp_path / f"converted-{rate}.mp3"
        target.write_bytes(mp3)
        stream, duration = _probe(ffprobe, target)
        assert stream["codec_name"] == "mp3"
        assert int(stream["sample_rate"]) == rate
        assert stream["channels"] == 1
        assert duration == pytest.approx(0.5, abs=0.08)


class TestSynthesis:
    def test_default_mp3_bytes_pass_through(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core)
        calls = {}
        _fake_synthesis(monkeypatch, core, b"ID3fake-mp3-bytes", calls)

        target = tmp_path / "reply.mp3"
        written = core.synthesize_to_file("hello", str(target))

        assert written == str(target)
        assert target.read_bytes() == b"ID3fake-mp3-bytes"
        assert calls["response_format"] == "mp3"

    def test_pcm_rate_is_forwarded_to_the_converter(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm", pcm_sample_rate=16000)
        calls = {}
        _fake_synthesis(monkeypatch, core, b"\x00\x00", calls)
        converted = {}

        def fake_convert(audio, *, sample_rate, ffmpeg):
            converted.update({"bytes": audio, "sample_rate": sample_rate, "ffmpeg": ffmpeg})
            return b"ID3converted"

        monkeypatch.setattr(core, "ffmpeg_path", lambda: "/fake/ffmpeg")
        monkeypatch.setattr(core, "pcm16le_to_mp3", fake_convert)

        target = tmp_path / "reply.wav"
        written = core.synthesize_to_file("hello", str(target))

        assert written == str(tmp_path / "reply.mp3")
        assert target.with_suffix(".mp3").read_bytes() == b"ID3converted"
        assert converted == {
            "bytes": b"\x00\x00", "sample_rate": 16000, "ffmpeg": "/fake/ffmpeg",
        }
        assert calls["response_format"] == "pcm"

    def test_real_pcm_response_is_converted_before_writing(self, monkeypatch, tmp_path):
        ffmpeg, ffprobe = _ffmpeg_and_probe()
        core = _core()
        config = _pcm_config(tmp_path)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        calls = {}
        _fake_synthesis(monkeypatch, core, _pcm(24000, 0.4), calls)

        target = tmp_path / "reply.wav"
        written = core.synthesize_to_file("hello", str(target), config=config)

        assert written == str(tmp_path / "reply.mp3")
        assert calls["response_format"] == "pcm"
        assert calls["model"] == "google/gemini-3.8-flash-tts"
        assert calls["voice"] == "Puck"
        stream, duration = _probe(ffprobe, pathlib.Path(written))
        assert stream["codec_name"] == "mp3"
        assert int(stream["sample_rate"]) == 24000
        assert stream["channels"] == 1
        assert duration == pytest.approx(0.4, abs=0.1)

    def test_pcm_conversion_composes_with_local_speed(self, monkeypatch, tmp_path):
        ffmpeg, ffprobe = _ffmpeg_and_probe()
        core = _core()
        config = _pcm_config(
            tmp_path, model="x-ai/grok-voice-tts-1.0", voice="eve",
            rate="24000", speed="1.5",
        )
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        calls = {}
        _fake_synthesis(monkeypatch, core, _pcm(24000, 0.6), calls)

        written = core.synthesize_to_file("hello", str(tmp_path / "reply.mp3"), config=config)

        assert calls["speed"] is None, "grok ignores speed natively; it must be applied locally"
        stream, duration = _probe(ffprobe, pathlib.Path(written))
        assert stream["codec_name"] == "mp3"
        assert duration == pytest.approx(0.4, abs=0.12)

    def test_invalid_format_fails_before_the_request(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="wav")
        calls = []
        monkeypatch.setattr(core, "synthesize_request", lambda *a, **k: calls.append(1) or b"")

        with pytest.raises(ValueError, match="response_format"):
            core.synthesize_to_file("hello", str(tmp_path / "reply.mp3"))
        assert calls == []

    @pytest.mark.parametrize("rate", [True, "24000", 7999, 192001])
    def test_invalid_pcm_rate_fails_before_the_request(self, monkeypatch, tmp_path, rate):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm", pcm_sample_rate=rate)
        calls = []
        monkeypatch.setattr(core, "synthesize_request", lambda *a, **k: calls.append(1) or b"")

        with pytest.raises(ValueError, match="pcm_sample_rate"):
            core.synthesize_to_file("hello", str(tmp_path / "reply.mp3"))
        assert calls == []

    def test_missing_ffmpeg_fails_before_the_request(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm")
        calls = []
        monkeypatch.setattr(core, "ffmpeg_path", lambda: None)
        monkeypatch.setattr(core, "synthesize_request", lambda *a, **k: calls.append(1) or b"")

        with pytest.raises(RuntimeError, match="requires ffmpeg"):
            core.synthesize_to_file("hello", str(tmp_path / "reply.mp3"))
        assert calls == []

    def test_mp3_ignores_an_unused_pcm_rate(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="mp3", pcm_sample_rate="nonsense")
        calls = {}
        _fake_synthesis(monkeypatch, core, b"ID3fake-mp3-bytes", calls)

        target = tmp_path / "reply.mp3"
        core.synthesize_to_file("hello", str(target))
        assert target.read_bytes() == b"ID3fake-mp3-bytes"
        assert calls["response_format"] == "mp3"

    def test_empty_pcm_response_is_rejected(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm")
        _fake_synthesis(monkeypatch, core, b"", {})

        with pytest.raises(RuntimeError, match="returned no audio"):
            core.synthesize_to_file("hello", str(tmp_path / "reply.mp3"))

    def test_odd_pcm_response_is_rejected(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm")
        monkeypatch.setattr(core, "ffmpeg_path", lambda: "/fake/ffmpeg")
        _fake_synthesis(monkeypatch, core, b"\x00", {})

        target = tmp_path / "reply.mp3"
        with pytest.raises(RuntimeError, match="incomplete 16-bit sample"):
            core.synthesize_to_file("hello", str(target))
        assert not target.exists()

    def test_failed_conversion_leaves_an_existing_output_alone(self, monkeypatch, tmp_path):
        core = _core()
        _fake_settings(monkeypatch, core, response_format="pcm")
        monkeypatch.setattr(core, "ffmpeg_path", lambda: "/fake/ffmpeg")
        _fake_synthesis(monkeypatch, core, b"\x00\x00", {})

        def fail(*args, **kwargs):
            raise RuntimeError("conversion exploded")

        monkeypatch.setattr(core, "pcm16le_to_mp3", fail)
        target = tmp_path / "reply.mp3"
        target.write_bytes(b"ORIGINAL")

        with pytest.raises(RuntimeError, match="conversion exploded"):
            core.synthesize_to_file("hello", str(target))
        assert target.read_bytes() == b"ORIGINAL"


class TestEntrypoints:
    def test_command_shim_forwards_the_config_to_the_core(self, monkeypatch, tmp_path):
        core = _core()
        seen = {}

        def fake_synthesize(text, output_path, **options):
            seen.update({"text": text, "output_path": output_path, **options})
            return output_path

        monkeypatch.setattr(core, "synthesize_to_file", fake_synthesize)
        speak = _load("speak")
        target = tmp_path / "reply.mp3"

        rc = speak.main(["speak.py", "--config", "/tmp/hermes-config.yaml", "hello there", str(target)])

        assert rc == 0
        assert seen["text"] == "hello there"
        assert seen["output_path"] == str(target)
        assert seen["config"] == "/tmp/hermes-config.yaml"

    def test_registered_provider_delegates_to_the_core(self, monkeypatch, tmp_path):
        agent = types.ModuleType("agent")
        agent.__path__ = []
        provider_base = types.ModuleType("agent.tts_provider")

        class TTSProvider:
            pass

        provider_base.TTSProvider = TTSProvider
        provider_base.DEFAULT_OUTPUT_FORMAT = "mp3"
        monkeypatch.setitem(sys.modules, "agent", agent)
        monkeypatch.setitem(sys.modules, "agent.tts_provider", provider_base)

        provider_module = _load("tts")
        seen = {}

        def fake_core(text, output_path, **options):
            seen.update({"text": text, "output_path": output_path, **options})
            return output_path

        monkeypatch.setattr(provider_module, "synthesize_to_file", fake_core)
        target = tmp_path / "reply.mp3"

        written = provider_module.build_provider().synthesize(
            "hello", str(target), voice="Puck", model="google/gemini-3.8-flash-tts",
            speed=1.2, instructions="calm",
        )

        assert written == str(target)
        assert seen["text"] == "hello"
        assert seen["model"] == "google/gemini-3.8-flash-tts"
        assert seen["voice"] == "Puck"
        assert seen["speed"] == 1.2
        assert seen["instructions"] == "calm"
