"""Native microphone capture (sounddevice), free Korean STT (SpeechRecognition),
and non-blocking Windows SAPI5 Korean TTS for the floating desktop overlay app.
"""

from __future__ import annotations

import math
import platform
import struct
import subprocess
import threading
import time
from typing import Callable


def speak_text_async(text: str) -> None:
    """Speak Korean response asynchronously using native OS speech synthesis."""
    cleaned = (text or "").strip()
    if not cleaned:
        return

    def _run() -> None:
        system = platform.system()
        try:
            if system == "Windows":
                escaped = cleaned.replace("'", "''")
                ps_cmd = (
                    "Add-Type -AssemblyName System.Speech; "
                    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                    "$s.Rate = 1; "
                    f"$s.Speak('{escaped}')"
                )
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
            elif system == "Darwin":
                subprocess.run(["say", cleaned], check=False)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


class NativeVoiceRecorder:
    """Records 16kHz mono audio with live RMS level callback and auto-silence stop."""

    SAMPLE_RATE = 16000

    def __init__(
        self,
        on_level: Callable[[float], None] | None = None,
        on_transcript: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_done: Callable[[], None] | None = None,
    ):
        self.on_level = on_level or (lambda _: None)
        self.on_transcript = on_transcript or (lambda _: None)
        self.on_status = on_status or (lambda _: None)
        self.on_error = on_error or (lambda _: None)
        self.on_done = on_done or (lambda: None)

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

    def _record_and_transcribe(self) -> None:
        try:
            import numpy as np  # type: ignore
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            self.is_recording = False
            self.on_error(f"마이크 모듈을 불러올 수 없습니다: {exc}")
            self.on_done()
            return

        chunks: list[bytes] = []
        heard_speech = False
        last_speech_time = time.monotonic()
        start_time = last_speech_time
        speech_threshold = 0.018
        silence_timeout = 1.5
        max_duration = 14.0

        def callback(indata, frames, time_info, status):
            nonlocal heard_speech, last_speech_time
            if self._stop_event.is_set():
                return
            mono = indata[:, 0]
            rms = float(np.sqrt(np.mean(mono * mono)))
            level = min(1.0, rms * 14.0)
            self.on_level(level)

            now = time.monotonic()
            if rms >= speech_threshold:
                heard_speech = True
                last_speech_time = now

            pcm16 = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16)
            chunks.append(pcm16.tobytes())

            if heard_speech and (now - last_speech_time) >= silence_timeout:
                self._stop_event.set()
            elif (now - start_time) >= max_duration:
                self._stop_event.set()

        try:
            self.on_status("LISTENING // 말씀해 주세요…")
            with sd.InputStream(
                samplerate=self.SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=1024,
                callback=callback,
            ):
                while not self._stop_event.is_set():
                    time.sleep(0.05)
        except Exception as exc:
            self.is_recording = False
            self.on_level(0.0)
            self.on_error(f"마이크 접근 실패: {exc}")
            self.on_done()
            return

        self.is_recording = False
        self.on_level(0.0)

        pcm_bytes = b"".join(chunks)
        if not pcm_bytes:
            self.on_error("녹음된 음성이 없습니다.")
            self.on_done()
            return

        self.on_status("TRANSCRIBING // 음성을 텍스트로 변환 중…")
        try:
            import speech_recognition as sr  # type: ignore

            recognizer = sr.Recognizer()
            audio = sr.AudioData(pcm_bytes, self.SAMPLE_RATE, 2)
            text = recognizer.recognize_google(audio, language="ko-KR")
            if text.strip():
                self.on_transcript(text.strip())
            else:
                self.on_error("음성을 인식하지 못했습니다. 다시 말씀해 주세요.")
        except Exception as exc:
            self.on_error(f"음성 인식 실패: {exc}")
        finally:
            self.on_done()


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
