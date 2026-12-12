"""Assistant personas (jarvis / friday / coach) mapping voice, theme preset, and tone.

Inspired by openjavis persona switching, implemented with zero external dependencies.
"""

from __future__ import annotations

from typing import Any

DEFAULT_PERSONA = "jarvis"
PERSONA_SETTING_KEY = "persona"  # SQLite settings key shared by the overlay and the web app

PERSONAS: dict[str, dict[str, str]] = {
    "jarvis": {
        "id": "jarvis",
        "label": "자비스 (정중 · 차분)",
        "voice": "injoon",
        "themePreset": "cyber_cyan",
        "prompt": "당신은 영화 속 J.A.R.V.I.S.처럼 정중하고 침착하며 핵심만 간결하게 보고하는 개인 AI 비서입니다.",
    },
    "friday": {
        "id": "friday",
        "label": "프라이데이 (친근 · 활기)",
        "voice": "sunhi",
        "themePreset": "stark_gold",
        "prompt": "당신은 친근하고 밝은 말투로 빠르게 도와주는 개인 AI 비서 프라이데이입니다.",
    },
    "coach": {
        "id": "coach",
        "label": "업무 코치 (간결 · 실행 중심)",
        "voice": "injoon",
        "themePreset": "emerald",
        "prompt": "당신은 불필요한 수식어 없이 결론과 다음 실행 단계만 명확히 제시하는 업무 코치 비서입니다.",
    },
}


def resolve_persona(persona_id: Any) -> str:
    """Return a valid persona key, falling back to DEFAULT_PERSONA."""
    if isinstance(persona_id, str):
        key = persona_id.strip().lower()
        if key in PERSONAS:
            return key
    return DEFAULT_PERSONA


def get_persona(persona_id: Any = None) -> dict[str, str]:
    """Return a copy of the persona descriptor."""
    return dict(PERSONAS[resolve_persona(persona_id)])


def persona_prompt_prefix(persona_id: Any = None) -> str:
    """Return the system tone instruction for the active persona."""
    return PERSONAS[resolve_persona(persona_id)]["prompt"]
