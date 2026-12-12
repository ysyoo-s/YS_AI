"""Phase 1 Wake Word detection, fuzzy Korean matching, and state machine.

Designed for YS_AI (offline, zero-dependency Python 3 standard library).
Provides:
- WakeWordConfig: wake words, Korean phonetic aliases, sensitivity, cooldowns
- WakeWordMatcher: prefix/fuzzy matching and follow-up command extraction
- WakeWordEngine: abstract interface for pluggable backends (e.g. openWakeWord)
- WakeWordStateMachine: IDLE -> WAKE_DETECTED -> LISTENING_COMMAND -> PROCESSING -> SPEAKING

Phase 3 adds an optional fully-offline audio backend:
- AudioRingBuffer: fixed-size rolling PCM buffer (default 2s pre-roll)
- is_openwakeword_available(): cheap optional-dependency probe (no import)
- OpenWakeWordEngine: openWakeWord ONNX detector (lazy import, injectable predictor)
"""

from __future__ import annotations

import importlib.util
import re
import sys
import time
from abc import ABC, abstractmethod
from array import array
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple


DEFAULT_WAKE_WORDS: Tuple[str, ...] = (
    "자비스",
    "헤이 자비스",
    "jarvis",
    "hey jarvis",
)

DEFAULT_ALIASES: Dict[str, Tuple[str, ...]] = {
    "자비스": ("자비서", "자비수", "자비스야", "자비스님", "자비쓰"),
    "헤이 자비스": ("헤이자비스", "헤이 자비서", "헤이 자비수"),
    "jarvis": ("jarvice", "jarvas"),
    "hey jarvis": ("hey jarvice", "heyjarvis"),
}

_PUNCT_RE = re.compile(r"[^\w\s가-힣]")
_SPACE_RE = re.compile(r"\s+")
_LEADING_FILLER_RE = re.compile(r"^[\s,!?.~·\-:;]+")


def normalize_text(text: str) -> str:
    """Normalize text for wake word matching (lowercase, strip punctuation, collapse spaces)."""
    cleaned = _PUNCT_RE.sub(" ", text or "").lower()
    return _SPACE_RE.sub(" ", cleaned).strip()


def validate_wake_word(word: str) -> Tuple[bool, str]:
    """Validate a candidate wake word to reduce false positives."""
    normalized = normalize_text(word)
    compact = normalized.replace(" ", "")
    if not compact:
        return False, "호출어를 입력해 주세요."
    if len(compact) < 2:
        return False, "오인식 방지를 위해 호출어는 최소 2글자 이상이어야 합니다."
    return True, ""


@dataclass(frozen=True)
class WakeWordConfig:
    wake_words: Tuple[str, ...] = DEFAULT_WAKE_WORDS
    aliases: Dict[str, Tuple[str, ...]] = field(default_factory=lambda: dict(DEFAULT_ALIASES))
    sensitivity: float = 0.75  # 0.0 (strictest) .. 1.0 (most permissive)
    prefix_only: bool = True
    cooldown_seconds: float = 1.5
    command_timeout_seconds: float = 4.0
    tts_cooldown_seconds: float = 0.3

    def similarity_threshold(self) -> float:
        """Convert sensitivity (0.0..1.0) into SequenceMatcher threshold (0.95..0.65)."""
        clamped = max(0.0, min(1.0, float(self.sensitivity)))
        return 0.95 - (0.30 * clamped)


@dataclass(frozen=True)
class WakeWordMatch:
    matched: bool
    wake_word: str = ""
    matched_text: str = ""
    command: str = ""
    score: float = 0.0


class WakeWordMatcher:
    """Matches Korean/English wake words with alias and fuzzy similarity support."""

    def __init__(self, config: Optional[WakeWordConfig] = None) -> None:
        self.config = config or WakeWordConfig()
        self._candidates: List[Tuple[str, str, int]] = self._build_candidates()

    def _build_candidates(self) -> List[Tuple[str, str, int]]:
        """Build (canonical_word, normalized_variant, token_count) sorted longest-first."""
        seen = set()
        candidates: List[Tuple[str, str, int]] = []
        for canonical in self.config.wake_words:
            norm_canonical = normalize_text(canonical)
            if not norm_canonical:
                continue
            variants = [norm_canonical]
            for alias in self.config.aliases.get(canonical, ()):
                norm_alias = normalize_text(alias)
                if norm_alias:
                    variants.append(norm_alias)
            for variant in variants:
                key = (canonical, variant)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append((canonical, variant, len(variant.split())))
        candidates.sort(key=lambda item: (item[2], len(item[1])), reverse=True)
        return candidates

    def match(self, transcript: str) -> WakeWordMatch:
        raw = (transcript or "").strip()
        if not raw:
            return WakeWordMatch(matched=False)

        norm = normalize_text(raw)
        if not norm:
            return WakeWordMatch(matched=False)

        tokens = norm.split()
        threshold = self.config.similarity_threshold()

        best_match: Optional[WakeWordMatch] = None

        for canonical, variant, token_count in self._candidates:
            if len(tokens) < token_count:
                continue

            max_start = 0 if self.config.prefix_only else (len(tokens) - token_count)
            for start_idx in range(max_start + 1):
                window_tokens = tokens[start_idx : start_idx + token_count]
                window = " ".join(window_tokens)

                score_spaced = SequenceMatcher(None, variant, window).ratio()
                score_compact = SequenceMatcher(
                    None,
                    variant.replace(" ", ""),
                    window.replace(" ", ""),
                ).ratio()
                score = max(score_spaced, score_compact)

                if score < threshold:
                    continue

                remaining_tokens = tokens[start_idx + token_count :]
                command = self._extract_command(raw, window_tokens, remaining_tokens, start_idx)

                candidate_match = WakeWordMatch(
                    matched=True,
                    wake_word=canonical,
                    matched_text=window,
                    command=command,
                    score=round(score, 4),
                )
                if best_match is None or candidate_match.score > best_match.score:
                    best_match = candidate_match
                    if score == 1.0 and start_idx == 0:
                        return best_match

            if token_count == 1 and tokens:
                compact_variant = variant.replace(" ", "")
                first_token = tokens[0]
                if (
                    len(first_token) > len(compact_variant)
                    and first_token.startswith(compact_variant)
                    and first_token[len(compact_variant) :] in ("야", "아", "님", "요", "씨")
                ):
                    command = " ".join(tokens[1:]).strip()
                    return WakeWordMatch(
                        matched=True,
                        wake_word=canonical,
                        matched_text=first_token,
                        command=command,
                        score=1.0,
                    )

        return best_match if best_match is not None else WakeWordMatch(matched=False)

    @staticmethod
    def _extract_command(
        raw: str,
        matched_tokens: List[str],
        remaining_tokens: List[str],
        start_idx: int,
    ) -> str:
        """Preserve original casing/punctuation in the trailing command when possible."""
        if not remaining_tokens:
            return ""
        if start_idx == 0:
            pattern = r"^\s*" + r"[\s,!?.~·\-:;]+".join(re.escape(t) for t in matched_tokens)
            stripped = re.sub(pattern, "", raw, count=1, flags=re.IGNORECASE)
            stripped = _LEADING_FILLER_RE.sub("", stripped).strip()
            if stripped:
                return stripped
        return " ".join(remaining_tokens).strip()


class WakeWordEngine(ABC):
    """Abstract interface for wake word detection backends."""

    @abstractmethod
    def detect_from_text(self, transcript: str) -> WakeWordMatch:
        """Detect wake word from a text transcript."""

    def detect_from_pcm(self, pcm_bytes: bytes, sample_rate: int = 16000) -> WakeWordMatch:
        """Optional audio-level detection hook for ONNX backends like openWakeWord."""
        return WakeWordMatch(matched=False)


class TranscriptWakeWordEngine(WakeWordEngine):
    """Default Phase 1 wake word engine backed by WakeWordMatcher."""

    def __init__(self, config: Optional[WakeWordConfig] = None) -> None:
        self.matcher = WakeWordMatcher(config)

    def detect_from_text(self, transcript: str) -> WakeWordMatch:
        return self.matcher.match(transcript)


# ---------------------------------------------------------------------------
# Phase 3: offline audio backend (optional openWakeWord / onnxruntime)
# ---------------------------------------------------------------------------

PCM_SAMPLE_RATE = 16000
PCM_SAMPLE_WIDTH = 2  # 16-bit mono


class AudioRingBuffer:
    """Keeps only the most recent ``seconds`` of 16-bit mono PCM (pre-roll audio)."""

    def __init__(
        self,
        seconds: float = 2.0,
        sample_rate: int = PCM_SAMPLE_RATE,
        sample_width: int = PCM_SAMPLE_WIDTH,
    ) -> None:
        capacity = int(round(seconds * sample_rate)) * sample_width
        if capacity <= 0:
            raise ValueError("AudioRingBuffer capacity must be positive")
        self.capacity = capacity
        self.sample_width = sample_width
        self._buf = bytearray()

    def append(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        self._buf.extend(pcm_bytes)
        overflow = len(self._buf) - self.capacity
        if overflow > 0:
            # Keep sample alignment when trimming the oldest audio.
            overflow += (-overflow) % self.sample_width
            del self._buf[:overflow]

    def snapshot(self) -> bytes:
        return bytes(self._buf)

    def clear(self) -> None:
        self._buf.clear()

    def __len__(self) -> int:
        return len(self._buf)


def is_openwakeword_available() -> bool:
    """True when the optional ``openwakeword`` package is installed (does not import it)."""
    try:
        return importlib.util.find_spec("openwakeword") is not None
    except (ImportError, ValueError):
        return False


def _pcm16_to_samples(pcm_bytes: bytes) -> Any:
    """Convert little-endian 16-bit PCM to an int16 array (numpy when available)."""
    usable = len(pcm_bytes) - (len(pcm_bytes) % PCM_SAMPLE_WIDTH)
    data = pcm_bytes[:usable]
    try:
        import numpy as np  # type: ignore

        return np.frombuffer(data, dtype="<i2")
    except ImportError:
        samples = array("h")
        samples.frombytes(data)
        if sys.byteorder == "big":
            samples.byteswap()
        return samples


class OpenWakeWordEngine(WakeWordEngine):
    """Fully-offline ONNX wake word detection via openWakeWord.

    ``predictor`` is any object with ``predict(int16_frame) -> {model_name: score}``.
    It is injectable for tests; otherwise ``openwakeword.model.Model`` is imported
    lazily on first audio frame, so constructing this engine never needs the package.
    Text transcripts are still matched with WakeWordMatcher (hybrid operation).
    """

    def __init__(
        self,
        config: Optional[WakeWordConfig] = None,
        model_names: Tuple[str, ...] = ("hey_jarvis",),
        predictor: Any = None,
    ) -> None:
        self.config = config or WakeWordConfig()
        self.model_names = tuple(model_names)
        self.matcher = WakeWordMatcher(self.config)
        self._predictor = predictor

    def score_threshold(self) -> float:
        """sensitivity 0.0 -> 1.0 (strict) .. 1.0 -> 0.5 (permissive); 0.75 -> 0.625."""
        clamped = max(0.0, min(1.0, float(self.config.sensitivity)))
        return 1.0 - (0.5 * clamped)

    def _load_predictor(self) -> Any:
        if self._predictor is None:
            from openwakeword.model import Model  # type: ignore  # optional dependency

            try:
                self._predictor = Model(wakeword_models=list(self.model_names), inference_framework="onnx")
            except Exception:
                # Pre-trained models are not bundled with the pip package: fetch once, retry.
                from openwakeword.utils import download_models  # type: ignore

                download_models(model_names=list(self.model_names))
                self._predictor = Model(wakeword_models=list(self.model_names), inference_framework="onnx")
        return self._predictor

    def detect_from_text(self, transcript: str) -> WakeWordMatch:
        return self.matcher.match(transcript)

    def detect_from_pcm(self, pcm_bytes: bytes, sample_rate: int = PCM_SAMPLE_RATE) -> WakeWordMatch:
        if not pcm_bytes or len(pcm_bytes) < PCM_SAMPLE_WIDTH or sample_rate != PCM_SAMPLE_RATE:
            return WakeWordMatch(matched=False)

        frame = _pcm16_to_samples(pcm_bytes)
        scores = self._load_predictor().predict(frame) or {}

        best_name, best_score = "", 0.0
        for name, score in dict(scores).items():
            value = float(score)
            if value > best_score:
                best_name, best_score = str(name), value

        if best_name and best_score >= self.score_threshold():
            return WakeWordMatch(
                matched=True,
                wake_word=best_name,
                matched_text=best_name,
                score=round(best_score, 4),
            )
        return WakeWordMatch(matched=False, score=round(best_score, 4))


class AssistantState(str, Enum):
    IDLE = "idle"
    WAKE_DETECTED = "wake_detected"
    LISTENING_COMMAND = "listening_command"
    PROCESSING = "processing"
    SPEAKING = "speaking"
    AWAITING_CONFIRMATION = "awaiting_confirmation"


CONFIRM_TIMEOUT_SECONDS = 8.0
CONFIRM_YES_WORDS = ("응", "예", "네", "그래", "실행해", "확인", "해줘", "좋아")
CONFIRM_NO_WORDS = ("아니", "취소", "그만", "안해", "안 해", "하지마", "하지 마", "싫어")


def classify_confirmation(transcript: str) -> Optional[str]:
    """Spoken reply to "…할까요?": "yes", "no" or None (unclear). A "no" word always wins."""
    text = (transcript or "").strip().lower()
    if not text:
        return None
    if any(word in text for word in CONFIRM_NO_WORDS):
        return "no"
    if any(word in text for word in CONFIRM_YES_WORDS):
        return "yes"
    return None


_CALL_END_RE = re.compile(
    r"^(이제|그만|그럼)*(대화|통화)(모드)?(를|을|는)?(끝|종료|그만)"
    r"(내|낼게|낼래|내자|내줘|하자|할게|할래|해|해줘|해주세요|합니다|이야|났어)?(요)?$"
)


def is_call_end_phrase(transcript: str, wake_words: Tuple[str, ...] = ()) -> bool:
    """"대화 끝" / "자비스, 통화 종료해줘". The whole utterance must be the request, so
    "통화 종료 버튼 눌러줘" or "대화 끝나면 알려줘" stay ordinary commands."""
    compact = normalize_text(transcript).replace(" ", "")
    for word in sorted((normalize_text(w).replace(" ", "") for w in wake_words), key=len, reverse=True):
        if word and compact.startswith(word):
            compact = compact[len(word):]
            break
    return bool(_CALL_END_RE.match(compact))


class WakeWordStateMachine:
    """Manages assistant voice interaction states, cooldowns, and echo suppression."""

    def __init__(
        self,
        config: Optional[WakeWordConfig] = None,
        engine: Optional[WakeWordEngine] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or WakeWordConfig()
        self.engine = engine or TranscriptWakeWordEngine(self.config)
        self.engine_name: str = "openwakeword" if isinstance(self.engine, OpenWakeWordEngine) else "transcript"
        self._clock = clock
        self.state: AssistantState = AssistantState.IDLE
        self.enabled: bool = True
        self._last_trigger_ts: float = -1e9
        self._listening_since_ts: float = 0.0
        self._tts_ended_ts: float = -1e9
        self.pending_action: Optional[Dict[str, Any]] = None
        self._confirm_since_ts: float = 0.0
        # Continuous conversation: no wake word needed until "대화 끝". Works with the wake
        # word off too, and is never persisted (a restart must not reopen the microphone).
        self.call_mode: bool = False

    def set_enabled(self, enabled: bool) -> None:
        """Toggle wake word listening ON/OFF (privacy control)."""
        self.enabled = bool(enabled)
        if not self.enabled and self.pending_action is None:
            self.state = AssistantState.IDLE

    # -- spoken confirmation ("창을 닫을까요?" -> "예") -------------------------------
    # Works whether or not the wake word is enabled: it answers an explicit question.

    def request_confirmation(self, action: Dict[str, Any], now: Optional[float] = None) -> None:
        """Hold ``action`` until a yes/no reply; the 8s window restarts when the question's TTS ends."""
        self.pending_action = action
        self._confirm_since_ts = now if now is not None else self._clock()
        self.state = AssistantState.AWAITING_CONFIRMATION

    def answer_confirmation(self, transcript: str, now: Optional[float] = None) -> Dict[str, Any]:
        ts = now if now is not None else self._clock()
        if self.check_timeout(ts) or self.pending_action is None:
            return {"action": "ignored", "reason": "no_pending_confirmation", "state": self.state.value}
        verdict = classify_confirmation(transcript)
        if verdict is None:
            return {"action": "ignored", "reason": "unclear_confirmation", "state": self.state.value}
        pending, self.pending_action = self.pending_action, None
        if verdict == "yes":
            self.state = AssistantState.PROCESSING
            return {"action": "confirmed", "pending": pending, "state": self.state.value}
        self.state = AssistantState.IDLE
        return {"action": "cancelled", "pending": pending, "state": self.state.value}

    def on_tts_start(self, now: Optional[float] = None) -> None:
        """Enter SPEAKING state to suppress self-triggering from speaker output."""
        _ = now if now is not None else self._clock()
        self.state = AssistantState.SPEAKING

    def on_tts_end(self, now: Optional[float] = None) -> None:
        """Leave SPEAKING state and record timestamp for post-TTS echo cooldown."""
        ts = now if now is not None else self._clock()
        self._tts_ended_ts = ts
        if self.pending_action is not None:  # the question was just asked: wait for the answer
            self.state = AssistantState.AWAITING_CONFIRMATION
            self._confirm_since_ts = ts
            return
        self.state = AssistantState.IDLE

    def finish_processing(self, has_tts: bool = False, now: Optional[float] = None) -> None:
        ts = now if now is not None else self._clock()
        if has_tts:
            self.on_tts_start(ts)
        else:
            self.state = AssistantState.IDLE

    def check_timeout(self, now: Optional[float] = None) -> bool:
        """Return True and reset to IDLE if LISTENING_COMMAND or a confirmation timed out."""
        ts = now if now is not None else self._clock()
        if (
            self.state == AssistantState.AWAITING_CONFIRMATION
            and (ts - self._confirm_since_ts) >= CONFIRM_TIMEOUT_SECONDS
        ):
            self.pending_action = None
            self.state = AssistantState.IDLE
            return True
        if (
            self.state == AssistantState.LISTENING_COMMAND
            and (ts - self._listening_since_ts) >= self.config.command_timeout_seconds
        ):
            self.state = AssistantState.IDLE
            return True
        return False

    def on_transcript(self, transcript: str, now: Optional[float] = None) -> Dict[str, Any]:
        """Process an incoming STT transcript and return the resulting action dict."""
        ts = now if now is not None else self._clock()
        text = (transcript or "").strip()

        if not self.enabled and not self.call_mode:
            return {"action": "ignored", "reason": "disabled", "state": self.state.value}

        if self.state == AssistantState.SPEAKING:
            return {"action": "ignored", "reason": "speaking_echo_guard", "state": self.state.value}

        if (ts - self._tts_ended_ts) < self.config.tts_cooldown_seconds:
            return {"action": "ignored", "reason": "tts_cooldown", "state": self.state.value}

        self.check_timeout(ts)

        if not text:
            return {"action": "ignored", "reason": "empty", "state": self.state.value}

        if (
            self.call_mode
            and self.state in (AssistantState.IDLE, AssistantState.LISTENING_COMMAND)
            and is_call_end_phrase(text, self.config.wake_words)
        ):
            self.call_mode = False
            self.state = AssistantState.IDLE
            return {"action": "call_ended", "state": self.state.value}

        if self.state == AssistantState.LISTENING_COMMAND:
            self.state = AssistantState.PROCESSING
            return {
                "action": "execute_command",
                "command": text,
                "state": self.state.value,
            }

        if self.state != AssistantState.IDLE:
            return {"action": "ignored", "reason": "busy", "state": self.state.value}

        if not self.call_mode and (ts - self._last_trigger_ts) < self.config.cooldown_seconds:
            return {"action": "ignored", "reason": "cooldown", "state": self.state.value}

        result = self.engine.detect_from_text(text)
        if not result.matched:
            if self.call_mode:
                self.state = AssistantState.PROCESSING
                return {"action": "execute_command", "command": text, "state": self.state.value}
            return {"action": "ignored", "reason": "no_wake_word", "state": self.state.value}

        self._last_trigger_ts = ts
        self.state = AssistantState.WAKE_DETECTED

        if result.command:
            self.state = AssistantState.PROCESSING
            return {
                "action": "execute_command",
                "wake_word": result.wake_word,
                "command": result.command,
                "score": result.score,
                "state": self.state.value,
            }

        self.state = AssistantState.LISTENING_COMMAND
        self._listening_since_ts = ts
        return {
            "action": "prompt_command",
            "wake_word": result.wake_word,
            "score": result.score,
            "state": self.state.value,
        }

    def on_wake_detected(self, match: WakeWordMatch, now: Optional[float] = None) -> Dict[str, Any]:
        """Feed an audio-level detection (e.g. OpenWakeWordEngine.detect_from_pcm).

        Applies the same guards as transcripts (disabled, TTS echo, cooldown, busy).
        On success the machine waits for the follow-up command transcript.
        """
        ts = now if now is not None else self._clock()
        if not self.enabled:
            return {"action": "ignored", "reason": "disabled", "state": self.state.value}
        if self.state == AssistantState.SPEAKING:
            return {"action": "ignored", "reason": "speaking_echo_guard", "state": self.state.value}
        if (ts - self._tts_ended_ts) < self.config.tts_cooldown_seconds:
            return {"action": "ignored", "reason": "tts_cooldown", "state": self.state.value}
        self.check_timeout(ts)
        if not match.matched:
            return {"action": "ignored", "reason": "no_wake_word", "state": self.state.value}
        if self.state != AssistantState.IDLE:
            return {"action": "ignored", "reason": "busy", "state": self.state.value}
        if (ts - self._last_trigger_ts) < self.config.cooldown_seconds:
            return {"action": "ignored", "reason": "cooldown", "state": self.state.value}

        self._last_trigger_ts = ts
        self.state = AssistantState.LISTENING_COMMAND
        self._listening_since_ts = ts
        return {
            "action": "prompt_command",
            "wake_word": match.wake_word,
            "score": match.score,
            "state": self.state.value,
        }

    def reset(self) -> None:
        """Force IDLE (e.g. after a recording/judgment error) without touching cooldowns."""
        self.pending_action = None
        self.state = AssistantState.IDLE


# ---------------------------------------------------------------------------
# Phase 2: persisted user settings <-> state machine helpers
# (shared by local_app.py REST API and jarvis_overlay.py)
# ---------------------------------------------------------------------------

DEFAULT_WAKE_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "wakeWords": ["자비스", "헤이 자비스"],
    "sensitivity": 0.75,
    "prefixOnly": True,
    # Phase 3: "transcript" (STT text matching, default) | "openwakeword" (offline ONNX,
    # optional dependency) | "auto" (openwakeword when installed, else transcript)
    "engine": "transcript",
}

WAKE_ENGINE_CHOICES: Tuple[str, ...] = ("transcript", "openwakeword", "auto")


def default_wake_settings() -> Dict[str, Any]:
    """Return a fresh copy of the default wake word settings."""
    return {**DEFAULT_WAKE_SETTINGS, "wakeWords": list(DEFAULT_WAKE_SETTINGS["wakeWords"])}


def normalize_wake_settings(
    raw: Any,
    base: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate a (partial) settings payload and merge it onto ``base``.

    Returns ``(settings, "")`` on success or ``(None, reason)`` when invalid.
    Keys missing from ``raw`` keep their value from ``base`` (or the defaults).
    """
    if not isinstance(raw, dict):
        return None, "설정 형식이 올바르지 않습니다."

    merged = default_wake_settings()
    if base:
        merged.update({k: base[k] for k in DEFAULT_WAKE_SETTINGS if k in base})

    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            return None, "enabled 값은 true/false 여야 합니다."
        merged["enabled"] = raw["enabled"]

    if "prefixOnly" in raw:
        if not isinstance(raw["prefixOnly"], bool):
            return None, "prefixOnly 값은 true/false 여야 합니다."
        merged["prefixOnly"] = raw["prefixOnly"]

    if "sensitivity" in raw:
        value = raw["sensitivity"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "민감도는 0.0~1.0 사이 숫자여야 합니다."
        if not 0.0 <= float(value) <= 1.0:
            return None, "민감도는 0.0~1.0 사이 숫자여야 합니다."
        merged["sensitivity"] = float(value)

    if "wakeWords" in raw:
        words = raw["wakeWords"]
        if isinstance(words, str):
            words = [w for w in words.split(",")]
        if not isinstance(words, list) or not words:
            return None, "호출어를 1개 이상 입력해 주세요."
        cleaned: List[str] = []
        for word in words:
            if not isinstance(word, str):
                return None, "호출어는 문자열이어야 합니다."
            ok, reason = validate_wake_word(word)
            if not ok:
                return None, f"'{word.strip()}': {reason}"
            stripped = word.strip()
            if stripped not in cleaned:
                cleaned.append(stripped)
        merged["wakeWords"] = cleaned

    if "engine" in raw:
        engine = raw["engine"]
        if engine not in WAKE_ENGINE_CHOICES:
            return None, "호출어 엔진은 transcript, openwakeword, auto 중 하나여야 합니다."
        merged["engine"] = engine

    return merged, ""


# ---------------------------------------------------------------------------
# Single source of truth shared by the web app and the desktop overlay:
# LocalStorage settings table, key "wake_word". The overlay's legacy
# data/config.json wake keys are migrated once and ignored afterwards.
# ---------------------------------------------------------------------------

WAKE_WORD_SETTING_KEY = "wake_word"

# shared settings key -> overlay config.json key
LEGACY_CONFIG_WAKE_KEYS: Dict[str, str] = {
    "enabled": "wakeWordEnabled",
    "wakeWords": "wakeWords",
    "sensitivity": "wakeWordSensitivity",
    "engine": "wakeWordEngine",
    "prefixOnly": "wakeWordPrefixOnly",
}


def wake_settings_from_legacy_config(config: Any) -> Dict[str, Any]:
    """Pick the wake word fields out of an overlay config dict (missing keys skipped)."""
    if not isinstance(config, dict):
        return {}
    return {key: config[cfg_key] for key, cfg_key in LEGACY_CONFIG_WAKE_KEYS.items() if cfg_key in config}


def wake_settings_to_config(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Shared settings -> overlay config keys (for code that still reads config[...])."""
    return {cfg_key: settings[key] for key, cfg_key in LEGACY_CONFIG_WAKE_KEYS.items() if key in settings}


def _safe_wake_settings(raw: Any) -> Dict[str, Any]:
    """Validate; on any invalid field fall back to defaults (keeping a valid ON/OFF flag)."""
    settings, _ = normalize_wake_settings(raw if isinstance(raw, dict) else {})
    if settings is not None:
        return settings
    fallback = default_wake_settings()
    if isinstance(raw, dict) and isinstance(raw.get("enabled"), bool):
        fallback["enabled"] = raw["enabled"]
    return fallback


def load_shared_wake_settings(storage: Any, legacy_config: Any = None) -> Dict[str, Any]:
    """Read wake settings from SQLite, migrating the overlay's config.json once.

    - A stored value wins (and a corrupted stored value is repaired with defaults).
    - Nothing stored yet: legacy config.json fields are validated and saved (1회 마이그레이션);
      invalid legacy values (e.g. wakeWords ["야"]) fall back to defaults instead of crashing.
    """
    saved = storage.get_setting(WAKE_WORD_SETTING_KEY)
    if isinstance(saved, dict):
        settings = _safe_wake_settings(saved)
        if settings != saved:
            storage.set_setting(WAKE_WORD_SETTING_KEY, settings)
        return settings
    settings = _safe_wake_settings(wake_settings_from_legacy_config(legacy_config))
    storage.set_setting(WAKE_WORD_SETTING_KEY, settings)
    return settings


def save_shared_wake_settings(storage: Any, raw: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate a (partial) update against the stored value and persist it."""
    current = load_shared_wake_settings(storage)
    settings, error = normalize_wake_settings(raw, base=current)
    if settings is None:
        return None, error
    storage.set_setting(WAKE_WORD_SETTING_KEY, settings)
    return settings, ""


def resolve_wake_engine(
    settings: Dict[str, Any],
    available: Optional[Callable[[], bool]] = None,
) -> str:
    """Return the engine actually used: "openwakeword" only when requested AND installed."""
    requested = settings.get("engine", "transcript")
    if requested in ("openwakeword", "auto"):
        probe = available or is_openwakeword_available
        if probe():
            return "openwakeword"
    return "transcript"


def build_wake_config(settings: Dict[str, Any]) -> WakeWordConfig:
    """Translate persisted settings into an immutable WakeWordConfig."""
    return WakeWordConfig(
        wake_words=tuple(settings.get("wakeWords") or DEFAULT_WAKE_SETTINGS["wakeWords"]),
        sensitivity=float(settings.get("sensitivity", DEFAULT_WAKE_SETTINGS["sensitivity"])),
        prefix_only=bool(settings.get("prefixOnly", DEFAULT_WAKE_SETTINGS["prefixOnly"])),
    )


def build_wake_machine(
    settings: Dict[str, Any],
    clock: Callable[[], float] = time.monotonic,
    available: Optional[Callable[[], bool]] = None,
    predictor: Any = None,
) -> WakeWordStateMachine:
    """Create a state machine from persisted settings (enabled flag included).

    ``engine: "openwakeword" | "auto"`` uses OpenWakeWordEngine only when the optional
    package is installed; otherwise it silently falls back to TranscriptWakeWordEngine.
    The chosen engine name is exposed as ``machine.engine_name``.
    """
    config = build_wake_config(settings)
    engine_name = resolve_wake_engine(settings, available)
    engine: WakeWordEngine
    if engine_name == "openwakeword":
        engine = OpenWakeWordEngine(config, predictor=predictor)
    else:
        engine = TranscriptWakeWordEngine(config)
    machine = WakeWordStateMachine(config, engine=engine, clock=clock)
    machine.engine_name = engine_name
    machine.set_enabled(bool(settings.get("enabled", False)))
    return machine
