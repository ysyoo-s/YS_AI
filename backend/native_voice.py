"""Upgraded native microphone capture with adaptive noise-floor VAD,
auto-gain normalization, silence trimming, device selection,
free Korean STT (Google + optional Groq Whisper), and Korean TTS
(optional local Qwen3-TTS server -> edge-tts neural voices -> SAPI5 offline).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import platform
import queue
import re
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable


def list_input_devices() -> list[dict[str, Any]]:
    """Return available audio input devices as [{index, name, samplerate}]."""
    try:
        import sounddevice as sd  # type: ignore

        devices = sd.query_devices()
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
        result: list[dict[str, Any]] = []
        for idx, dev in enumerate(devices):
            if dev.get("max_input_channels", 0) > 0:
                name = str(dev.get("name", f"Microphone {idx}"))
                result.append(
                    {
                        "index": idx,
                        "name": name,
                        "samplerate": int(dev.get("default_samplerate") or 16000),
                        "isDefault": idx == default_in,
                    }
                )
        return result
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Text-to-speech: edge-tts Korean neural voices with an offline system fallback
# ---------------------------------------------------------------------------

# preset key -> edge-tts ShortName ("system" = Windows SAPI5 / macOS say, fully offline)
TTS_VOICES: dict[str, str | None] = {
    "sunhi": "ko-KR-SunHiNeural",
    "injoon": "ko-KR-InJoonNeural",
    "qwen3": "ko-KR-SunHiNeural",  # local Qwen3-TTS server; this edge voice is its fallback
    "system": None,
}
TTS_VOICE_LABELS = {"sunhi": "선희", "injoon": "인준", "qwen3": "Qwen3", "system": "시스템"}
DEFAULT_QWEN3_TTS_URL = "http://127.0.0.1:8090/tts"
QWEN3_TTS_TIMEOUT_SECONDS = 30.0  # local model inference is slow on CPU
QWEN3_RETRY_SECONDS = 60.0  # a server that is off costs ~2s per attempt on Windows: don't retry every reply
DEFAULT_TTS_VOICE = "sunhi"
NEURAL_TTS_TIMEOUT_SECONDS = 6.0
TTS_TEMP_PREFIX = "ys_ai_tts_"
_STALE_TTS_SECONDS = 10 * 60
_RATE_PATTERN = re.compile(r"^[+-]\d{1,3}%$")

_logger = logging.getLogger("ys_ai.voice")
_mci_lock = threading.Lock()  # one MCI playback at a time (aliases are process-global)
_stop_event = threading.Event()  # set by stop_speaking(), cleared when the next reply starts
_qwen3_retry_at = 0.0  # time.monotonic() before which the Qwen3-TTS server is skipped
_playback: dict[str, Any] = {"alias": None, "send": None, "proc": None}  # what stop_speaking() can cut


def resolve_tts_voice(voice: Any) -> str:
    """Preset key for ``voice``: a preset key or an edge-tts ShortName; anything else -> default."""
    if isinstance(voice, str):
        value = voice.strip()
        if value.lower() in TTS_VOICES:
            return value.lower()
        for key, short_name in TTS_VOICES.items():
            if short_name and value.lower() == short_name.lower():
                return key
    return DEFAULT_TTS_VOICE


def _safe_rate(rate: Any) -> str:
    return rate if isinstance(rate, str) and _RATE_PATTERN.match(rate) else "+0%"


def cleanup_stale_tts_files(max_age_seconds: float = _STALE_TTS_SECONDS, now: float | None = None) -> int:
    """Remove leftover TTS audio files (e.g. after a crash mid-playback). Returns the count."""
    removed = 0
    current = time.time() if now is None else now
    try:
        for path in Path(tempfile.gettempdir()).glob(f"{TTS_TEMP_PREFIX}*"):
            try:
                if current - path.stat().st_mtime >= max_age_seconds:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def synthesize_neural_mp3(
    text: str,
    voice_name: str,
    rate: str = "+0%",
    timeout: float = NEURAL_TTS_TIMEOUT_SECONDS,
    *,
    edge_module: Any = None,
) -> str | None:
    """Render ``text`` to a temp .mp3 with edge-tts. Returns its path, or None on any failure.

    The file is removed here on failure; on success the caller owns (and deletes) it.
    """
    try:
        edge_tts = edge_module
        if edge_tts is None:
            import edge_tts  # type: ignore  # optional dependency
    except Exception:
        return None

    fd, path = tempfile.mkstemp(prefix=TTS_TEMP_PREFIX, suffix=".mp3")
    os.close(fd)
    try:
        communicate = edge_tts.Communicate(text, voice_name, rate=_safe_rate(rate))
        asyncio.run(asyncio.wait_for(communicate.save(path), timeout))
        if os.path.getsize(path) > 0:
            return path
    except Exception as exc:  # offline, timeout, service change...
        _logger.info("신경망 음성 합성 실패, 시스템 음성으로 전환: %s", exc)
    _remove_quietly(path)
    return None


def synthesize_qwen3_wav(
    text: str,
    url: str = DEFAULT_QWEN3_TTS_URL,
    timeout: float = QWEN3_TTS_TIMEOUT_SECONDS,
    *,
    urlopen: Any = None,
) -> str | None:
    """POST {"text", "lang"} to a local Qwen3-TTS server that answers with raw WAV bytes.

    Returns a temp .wav path the caller owns, or None on any failure (server off, bad answer).
    """
    if not str(url).lower().startswith(("http://", "https://")):  # urllib would also open file://
        _logger.warning("Qwen3-TTS 주소가 올바르지 않아 edge-tts로 전환합니다.")
        return None
    global _qwen3_retry_at
    if time.monotonic() < _qwen3_retry_at:
        return None
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"text": text, "lang": "ko"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with (urlopen or urllib.request.urlopen)(req, timeout=timeout) as resp:
            audio = resp.read()
        if audio[:4] != b"RIFF":
            raise ValueError("WAV 응답이 아닙니다")
        fd, path = tempfile.mkstemp(prefix=TTS_TEMP_PREFIX, suffix=".wav")
        with os.fdopen(fd, "wb") as handle:
            handle.write(audio)
        return path
    except Exception as exc:
        _qwen3_retry_at = time.monotonic() + QWEN3_RETRY_SECONDS
        _logger.info("Qwen3-TTS 합성 실패, edge-tts로 전환: %s", exc)
        return None


def _remove_quietly(path: str | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def play_mp3_blocking(path: str, *, platform_name: str | None = None, mci: Any = None) -> bool:
    """Play an mp3 / wav to completion without any console window. Returns False if it could not."""
    system = platform_name or platform.system()
    if system == "Windows":
        try:
            send = mci
            if send is None:
                import ctypes

                send = ctypes.windll.winmm.mciSendStringW  # type: ignore[attr-defined]
            alias = f"ys_tts_{threading.get_ident()}_{int(time.time() * 1000)}"
            with _mci_lock:
                if _stop_event.is_set():
                    return False
                if send(f'open "{path}" type mpegvideo alias {alias}', None, 0, None) != 0:
                    return False
                _playback.update(alias=alias, send=send)
                try:
                    return send(f"play {alias} wait", None, 0, None) == 0
                finally:
                    _playback.update(alias=None, send=None)
                    send(f"close {alias}", None, 0, None)  # releases the file so it can be deleted
        except Exception as exc:
            _logger.info("MP3 재생 실패: %s", exc)
            return False
    if system == "Darwin":
        try:
            return subprocess.run(["afplay", path], check=False).returncode == 0
        except Exception:
            return False
    return False


def speak_with_system_voice(text: str, *, platform_name: str | None = None) -> None:
    """Offline fallback: Windows SAPI5 via PowerShell (no window) or macOS ``say``."""
    system = platform_name or platform.system()
    if system == "Windows":
        escaped = text.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Rate = 1; "
            f"$s.Speak('{escaped}')"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = ["powershell", "-NoProfile", "-Command", ps_cmd]
    elif system == "Darwin":
        cmd, creationflags = ["say", text], 0
    else:
        return
    if _stop_event.is_set():
        return
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags
    )
    _playback["proc"] = proc  # stop_speaking() terminates it
    try:
        proc.wait()
    finally:
        _playback["proc"] = None


def stop_speaking() -> bool:
    """Cut off the current reply now (orb click / Esc / hotkey). True if something was playing.

    Stops the MCI neural playback or kills the SAPI5 process; the speaking thread then
    finishes normally (on_end still runs) and skips its system-voice fallback.
    """
    _stop_event.set()
    stopped = False
    alias, send = _playback.get("alias"), _playback.get("send")
    if alias and send is not None:
        try:
            stopped = send(f"stop {alias}", None, 0, None) == 0
        except Exception as exc:
            _logger.info("MCI 중단 실패: %s", exc)
    proc = _playback.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            stopped = True
        except OSError as exc:
            _logger.info("시스템 음성 중단 실패: %s", exc)
    return stopped


def speak_text_blocking(
    text: str,
    voice: str = DEFAULT_TTS_VOICE,
    rate: str = "+0%",
    on_start: Callable[[], None] | None = None,
    on_end: Callable[[], None] | None = None,
    *,
    synthesize: Callable[..., str | None] = synthesize_neural_mp3,
    play: Callable[[str], bool] = play_mp3_blocking,
    speak_system: Callable[[str], None] = speak_with_system_voice,
    qwen3_url: str = DEFAULT_QWEN3_TTS_URL,
    synthesize_qwen3: Callable[..., str | None] = synthesize_qwen3_wav,
) -> str:
    """Speak ``text`` on the calling thread.

    Returns the engine used: qwen3, neural, system, stopped or none.

    ``on_start`` runs before synthesis (the echo guard covers the whole utterance) and
    ``on_end`` always runs in ``finally``, whatever fails. The temp mp3 is always deleted.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return "none"
    _stop_event.clear()
    if on_start is not None:
        try:
            on_start()
        except Exception:
            pass
    used = "none"
    path: str | None = None
    try:
        key = resolve_tts_voice(voice)
        voice_name = TTS_VOICES[key]
        if voice_name:
            cleanup_stale_tts_files()
        if key == "qwen3":
            path = synthesize_qwen3(cleaned, qwen3_url)
            if path and play(path):
                used = "qwen3"
        if voice_name and used == "none" and not _stop_event.is_set():
            _remove_quietly(path)
            path = synthesize(cleaned, voice_name, rate)
            if path and play(path):
                used = "neural"
        if _stop_event.is_set():
            used = "stopped"
        elif used == "none":
            speak_system(cleaned)
            used = "system"
    except Exception as exc:
        _logger.warning("음성 출력 실패: %s", exc)
    finally:
        _remove_quietly(path)
        if on_end is not None:
            try:
                on_end()
            except Exception:
                pass
    return used


def speak_text_async(
    text: str,
    voice: str = DEFAULT_TTS_VOICE,
    rate: str = "+0%",
    on_start: Callable[[], None] | None = None,
    on_end: Callable[[], None] | None = None,
    qwen3_url: str = DEFAULT_QWEN3_TTS_URL,
) -> threading.Thread | None:
    """Speak Korean text on a daemon thread (neural voice, falling back to the system voice).

    ``on_start`` / ``on_end`` run on the worker thread (wake word echo guard); ``on_end``
    always runs, even on failure. Returns the worker thread, or None for empty text.
    """
    if not (text or "").strip():
        return None
    worker = threading.Thread(
        target=speak_text_blocking,
        args=(text, voice, rate, on_start, on_end),
        kwargs={"qwen3_url": qwen3_url},
        daemon=True,
    )
    worker.start()
    return worker


def normalize_and_trim_pcm(
    samples_f32: list[float],
    sample_rate: int,
    noise_floor: float = 0.005,
) -> bytes:
    """Remove DC offset, trim leading/trailing silence, apply auto-gain, and return 16-bit PCM."""
    if not samples_f32:
        return b""

    n = len(samples_f32)
    mean = sum(samples_f32) / n
    centered = [s - mean for s in samples_f32]

    # Frame-based silence trim (20ms frames) with 250ms padding
    frame_len = max(1, int(sample_rate * 0.02))
    threshold = max(0.006, noise_floor * 1.8)
    active_frames: list[int] = []
    for i in range(0, n, frame_len):
        chunk = centered[i : i + frame_len]
        rms = math.sqrt(sum(x * x for x in chunk) / len(chunk))
        if rms >= threshold:
            active_frames.append(i)

    if active_frames:
        pad = int(sample_rate * 0.25)
        start_idx = max(0, active_frames[0] - pad)
        end_idx = min(n, active_frames[-1] + frame_len + pad)
        trimmed = centered[start_idx:end_idx]
    else:
        trimmed = centered

    peak = max((abs(x) for x in trimmed), default=0.0)
    if peak > 1e-4:
        gain = min(14.0, 0.85 / peak)
        normalized = [max(-1.0, min(1.0, x * gain)) for x in trimmed]
    else:
        normalized = trimmed

    pcm_ints = [int(max(-32768, min(32767, round(x * 32767.0)))) for x in normalized]
    return struct.pack(f"<{len(pcm_ints)}h", *pcm_ints)


def pcm_to_wav_bytes(pcm16_bytes: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16_bytes)
    return buf.getvalue()


def transcribe_with_groq_whisper(wav_bytes: bytes, api_key: str) -> str:
    """High-accuracy Korean STT via Groq's free-tier Whisper Large v3 Turbo API."""
    boundary = "----VoiceAssistantBoundary7MA4YWxkTrZu0gW"
    parts = [
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode("utf-8"),
        wav_bytes,
        f"\r\n--{boundary}\r\n"
        'Content-Disposition: form-data; name="model"\r\n\r\n'
        "whisper-large-v3-turbo\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="language"\r\n\r\n'
        "ko\r\n"
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            # Cloudflare in front of Groq answers 403 to urllib's default User-Agent.
            "User-Agent": "YS-AI/1.1",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("text") or "").strip()


def transcribe_with_google(pcm16_bytes: bytes, sample_rate: int) -> str:
    """Free Korean STT via speech_recognition's Google Web Speech API."""
    import speech_recognition as sr  # type: ignore

    audio = sr.AudioData(pcm16_bytes, sample_rate, 2)
    return sr.Recognizer().recognize_google(audio, language="ko-KR")


def transcribe_pcm(pcm16_bytes: bytes, sample_rate: int, groq_api_key: str = "") -> str:
    """Groq Whisper when a key is set, falling back to Google STT if Groq fails."""
    if groq_api_key.strip():
        try:
            return transcribe_with_groq_whisper(pcm_to_wav_bytes(pcm16_bytes, sample_rate), groq_api_key)
        except Exception as exc:
            _logger.warning("Groq Whisper 실패, Google STT로 전환: %s", exc)
    return transcribe_with_google(pcm16_bytes, sample_rate)


class NativeVoiceRecorder:
    """Records microphone audio with adaptive noise calibration, auto-gain, and Korean STT."""

    def __init__(
        self,
        on_level: Callable[[float], None] | None = None,
        on_transcript: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_done: Callable[[], None] | None = None,
        device_index: int | None = None,
        groq_api_key: str = "",
    ):
        self.on_level = on_level or (lambda _: None)
        self.on_transcript = on_transcript or (lambda _: None)
        self.on_status = on_status or (lambda _: None)
        self.on_error = on_error or (lambda _: None)
        self.on_done = on_done or (lambda: None)
        self.device_index = device_index
        self.groq_api_key = groq_api_key

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.is_recording = False

    def start(self) -> None:
        if self.is_recording:
            return
        self._stop_event.clear()
        self.is_recording = True
        self._thread = threading.Thread(target=self._record_and_transcribe, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _open_stream(self, sd, callback):
        candidate_rates = [16000]
        try:
            dev_info = sd.query_devices(self.device_index, "input")
            native_rate = int(dev_info.get("default_samplerate") or 44100)
            if native_rate not in candidate_rates:
                candidate_rates.append(native_rate)
        except Exception:
            candidate_rates.extend([44100, 48000])

        last_err = None
        for rate in candidate_rates:
            try:
                stream = sd.InputStream(
                    device=self.device_index,
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    blocksize=int(rate * 0.04),
                    callback=callback,
                )
                return stream, rate
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"마이크 스트림을 열 수 없습니다: {last_err}")

    def _record_and_transcribe(self) -> None:
        try:
            import numpy as np  # type: ignore
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            self.is_recording = False
            self.on_error(f"마이크 모듈을 불러올 수 없습니다: {exc}")
            self.on_done()
            return

        captured_blocks: list[Any] = []
        calibration_rms: list[float] = []
        noise_floor = 0.008
        calibrated = False
        heard_speech = False
        start_time = time.monotonic()
        last_speech_time = start_time
        speech_start_time = 0.0

        calibration_secs = 0.32
        silence_timeout = 1.65
        min_speech_secs = 0.35
        max_duration = 16.0

        def callback(indata, frames, time_info, status):
            nonlocal noise_floor, calibrated, heard_speech, last_speech_time, speech_start_time
            if self._stop_event.is_set():
                return

            mono = indata[:, 0].copy()
            rms = float(np.sqrt(np.mean(mono * mono)))
            now = time.monotonic()
            elapsed = now - start_time

            if elapsed < calibration_secs:
                calibration_rms.append(rms)
                self.on_level(min(1.0, rms * 18.0))
                captured_blocks.append(mono)
                return

            if not calibrated:
                calibrated = True
                if calibration_rms:
                    sorted_c = sorted(calibration_rms)
                    noise_floor = sorted_c[len(sorted_c) // 2]
                noise_floor = max(0.002, min(0.06, noise_floor))

            # Visual meter normalized against noise floor
            level = min(1.0, max(0.0, (rms - noise_floor * 0.8) * 20.0))
            self.on_level(level)
            captured_blocks.append(mono)

            speech_threshold = max(0.008, noise_floor * 2.35)
            if rms >= speech_threshold:
                if not heard_speech:
                    heard_speech = True
                    speech_start_time = now
                last_speech_time = now

            if (
                heard_speech
                and (now - speech_start_time) >= min_speech_secs
                and (now - last_speech_time) >= silence_timeout
            ):
                self._stop_event.set()
            elif elapsed >= max_duration:
                self._stop_event.set()

        sample_rate = 16000
        try:
            self.on_status("듣고 있습니다… 말씀이 끝나면 자동으로 인식합니다")
            stream, sample_rate = self._open_stream(sd, callback)
            with stream:
                while not self._stop_event.is_set():
                    time.sleep(0.04)
        except Exception as exc:
            self.is_recording = False
            self.on_level(0.0)
            self.on_error(f"마이크 접근 실패: {exc}")
            self.on_done()
            return

        self.is_recording = False
        self.on_level(0.0)

        if not captured_blocks:
            self.on_error("녹음된 음성이 없습니다. 설정에서 마이크 장치를 확인해 주세요.")
            self.on_done()
            return

        all_samples = np.concatenate(captured_blocks).tolist()
        pcm_bytes = normalize_and_trim_pcm(all_samples, sample_rate, noise_floor=noise_floor)
        if len(pcm_bytes) < int(sample_rate * 0.2) * 2:
            self.on_error("목소리가 너무 짧거나 작습니다. 마이크 가까이에서 다시 말씀해 주세요.")
            self.on_done()
            return

        self.on_status("음성을 텍스트로 변환하는 중…")
        try:
            text = transcribe_pcm(pcm_bytes, sample_rate, self.groq_api_key or "")
            cleaned = (text or "").strip()
            if cleaned:
                self.on_transcript(cleaned)
            else:
                self.on_error("음성을 인식하지 못했습니다. 설정에서 마이크를 확인하거나 다시 말씀해 주세요.")
        except Exception as exc:
            self.on_error(f"음성 인식 실패: {exc}")
        finally:
            self.on_done()


class OfflineWakeListener:
    """Low-load, fully-offline wake word listener (Phase 3).

    Streams 16 kHz mono int16 audio in 80 ms frames (1280 samples), keeps a rolling
    pre-roll in an AudioRingBuffer and feeds every frame to ``engine.detect_from_pcm``
    (e.g. OpenWakeWordEngine). No network requests are made. On detection it calls
    ``on_detected(match, preroll_pcm)``. ``pause()`` / ``resume()`` drop audio while the
    assistant itself is speaking or another recorder owns the microphone.
    """

    SAMPLE_RATE = 16000
    FRAME_SAMPLES = 1280  # 80 ms at 16 kHz (openWakeWord's native frame size)

    def __init__(
        self,
        engine: Any,
        on_detected: Callable[[Any, bytes], None],
        on_error: Callable[[str], None] | None = None,
        device_index: int | None = None,
        preroll_seconds: float = 2.0,
        detect_cooldown_seconds: float = 1.5,
        clock: Callable[[], float] = time.monotonic,
    ):
        from backend.wake_word import AudioRingBuffer

        self.engine = engine
        self.on_detected = on_detected
        self.on_error = on_error or (lambda _: None)
        self.device_index = device_index
        self.detect_cooldown_seconds = detect_cooldown_seconds
        self.ring = AudioRingBuffer(preroll_seconds, self.SAMPLE_RATE)
        self._clock = clock
        self._last_detect_ts = -1e9
        self._frames: "queue.Queue[bytes]" = queue.Queue(maxsize=64)
        self._stop_event = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    @property
    def is_paused(self) -> bool:
        return self._paused.is_set()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def pause(self) -> None:
        self._paused.set()
        self.ring.clear()

    def resume(self) -> None:
        # Drop audio captured before/while paused (e.g. our own TTS) so it is never
        # fed to the detector after resuming: both the pre-roll and queued frames.
        self._drain_frames()
        self.ring.clear()
        self._paused.clear()

    def _drain_frames(self) -> int:
        dropped = 0
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                return dropped
            dropped += 1

    def process_frame(self, frame: bytes) -> Any:
        """Run one PCM frame through the detector. Returns the match when it fired."""
        if self._paused.is_set() or not frame:
            return None
        self.ring.append(frame)
        match = self.engine.detect_from_pcm(frame, self.SAMPLE_RATE)
        if not getattr(match, "matched", False):
            return None
        now = self._clock()
        if (now - self._last_detect_ts) < self.detect_cooldown_seconds:
            return None
        self._last_detect_ts = now
        preroll = self.ring.snapshot()
        self.ring.clear()
        self.on_detected(match, preroll)
        return match

    def _run(self) -> None:
        try:
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            self.on_error(f"오프라인 호출어용 마이크 모듈을 불러올 수 없습니다: {exc}")
            return

        def callback(indata, frames, time_info, status):  # audio thread: copy only
            if self._paused.is_set():
                return
            try:
                self._frames.put_nowait(indata.tobytes())
            except queue.Full:
                pass  # drop frames rather than block the audio driver

        try:
            stream = sd.InputStream(
                device=self.device_index,
                samplerate=self.SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=self.FRAME_SAMPLES,
                callback=callback,
            )
            with stream:
                while not self._stop_event.is_set():
                    try:
                        frame = self._frames.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    self.process_frame(frame)
        except Exception as exc:
            self.on_error(f"오프라인 호출어 엔진 오류: {exc}")


def compute_pcm_rms(pcm16_bytes: bytes) -> float:
    """Pure-Python RMS helper for testing without requiring audio hardware."""
    if not pcm16_bytes:
        return 0.0
    count = len(pcm16_bytes) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm16_bytes[: count * 2])
    mean_sq = sum((s / 32768.0) ** 2 for s in samples) / count
    return math.sqrt(mean_sq)
