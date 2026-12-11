"""Phase 1 Wake Word detection, fuzzy Korean matching, and state machine.

Designed for YS_AI (offline, zero-dependency Python 3 standard library).
Provides:
- WakeWordConfig: wake words, Korean phonetic aliases, sensitivity, cooldowns
- WakeWordMatcher: prefix/fuzzy matching and follow-up command extraction
- WakeWordEngine: abstract interface for pluggable backends (e.g. openWakeWord)
- WakeWordStateMachine: IDLE -> WAKE_DETECTED -> LISTENING_COMMAND -> PROCESSING -> SPEAKING
"""

from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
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


class AssistantState(str, Enum):
    IDLE = "idle"
    WAKE_DETECTED = "wake_detected"
    LISTENING_COMMAND = "listening_command"
    PROCESSING = "processing"
    SPEAKING = "speaking"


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
        self._clock = clock
        self.state: AssistantState = AssistantState.IDLE
        self.enabled: bool = True
        self._last_trigger_ts: float = -1e9
        self._listening_since_ts: float = 0.0
        self._tts_ended_ts: float = -1e9

    def set_enabled(self, enabled: bool) -> None:
        """Toggle wake word listening ON/OFF (privacy control)."""
        self.enabled = bool(enabled)
        if not self.enabled:
            self.state = AssistantState.IDLE

    def on_tts_start(self, now: Optional[float] = None) -> None:
        """Enter SPEAKING state to suppress self-triggering from speaker output."""
        _ = now if now is not None else self._clock()
        self.state = AssistantState.SPEAKING

    def on_tts_end(self, now: Optional[float] = None) -> None:
        """Leave SPEAKING state and record timestamp for post-TTS echo cooldown."""
        ts = now if now is not None else self._clock()
        self._tts_ended_ts = ts
        self.state = AssistantState.IDLE

    def finish_processing(self, has_tts: bool = False, now: Optional[float] = None) -> None:
        ts = now if now is not None else self._clock()
        if has_tts:
            self.on_tts_start(ts)
        else:
            self.state = AssistantState.IDLE

    def check_timeout(self, now: Optional[float] = None) -> bool:
        """Return True and reset to IDLE if LISTENING_COMMAND timed out."""
        ts = now if now is not None else self._clock()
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

        if not self.enabled:
            return {"action": "ignored", "reason": "disabled", "state": self.state.value}

        if self.state == AssistantState.SPEAKING:
            return {"action": "ignored", "reason": "speaking_echo_guard", "state": self.state.value}

        if (ts - self._tts_ended_ts) < self.config.tts_cooldown_seconds:
            return {"action": "ignored", "reason": "tts_cooldown", "state": self.state.value}

        self.check_timeout(ts)

        if not text:
            return {"action": "ignored", "reason": "empty", "state": self.state.value}

        if self.state == AssistantState.LISTENING_COMMAND:
            self.state = AssistantState.PROCESSING
            return {
                "action": "execute_command",
                "command": text,
                "state": self.state.value,
            }

        if self.state != AssistantState.IDLE:
            return {"action": "ignored", "reason": "busy", "state": self.state.value}

        if (ts - self._last_trigger_ts) < self.config.cooldown_seconds:
            return {"action": "ignored", "reason": "cooldown", "state": self.state.value}

        result = self.engine.detect_from_text(text)
        if not result.matched:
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


# ---------------------------------------------------------------------------
# Phase 2: persisted user settings <-> state machine helpers
# (shared by local_app.py REST API and jarvis_overlay.py)
# ---------------------------------------------------------------------------

DEFAULT_WAKE_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "wakeWords": ["자비스", "헤이 자비스"],
    "sensitivity": 0.75,
    "prefixOnly": True,
}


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

    return merged, ""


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
) -> WakeWordStateMachine:
    """Create a state machine from persisted settings (enabled flag included)."""
    machine = WakeWordStateMachine(build_wake_config(settings), clock=clock)
    machine.set_enabled(bool(settings.get("enabled", False)))
    return machine
