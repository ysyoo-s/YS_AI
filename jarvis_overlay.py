"""YS AI — Sleek Floating Glass & Fluid-Core Desktop Overlay (PySide6).

Frameless, transparent, always-on-top 3-layer telemetry orb over the Windows desktop
(state-themed: standby / listening / analyzing / speaking), paired with a layered
dark-glass HUD drawer, a 20-band live spectrum, microphone selector, adaptive Korean
STT, and Korean neural TTS (edge-tts) with an offline system-voice fallback.
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from string import Template
from typing import Any, Callable

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QBuffer,
    QEasingCurve,
    QIODevice,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QKeySequence,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from backend import APP_VERSION
from backend.app_logging import get_logger, log_file_path, setup_app_logger
from backend.desktop_actions import (
    DESKTOP_ACTION_TYPES,
    TimerManager,
    execute_desktop_action,
    timer_done_message,
)
from backend.hud_config import (
    AVATAR_MODES,
    ICOSA_EDGES,
    ICOSA_VERTICES,
    THEME_PRESETS,
    WIDGET_TYPES,
    default_hud_config,
    format_expense_summary,
    format_system_stats,
    get_system_stats,
    load_hud_config,
    orbit_ring,
    project_point,
    rotate_point,
    theme_css,
    validate_hud_config,
)
from backend.judgment_engine import describe_screen, judge_utterance, locate_on_screen
from backend.native_voice import (
    DEFAULT_QWEN3_TTS_URL,
    DEFAULT_TTS_VOICE,
    TTS_VOICE_LABELS,
    NativeVoiceRecorder,
    OfflineWakeListener,
    list_input_devices,
    resolve_tts_voice,
    speak_text_async,
    stop_speaking,
)
from backend.pc_control import get_foreground_window, is_safe as is_safe_pc_command, run_pc_command
from backend.personas import DEFAULT_PERSONA, PERSONA_SETTING_KEY, PERSONAS, resolve_persona
from backend.startup import (
    is_elevated_startup_enabled,
    is_startup_enabled,
    set_elevated_startup_enabled,
    set_startup_enabled,
)
from backend.storage import LocalStorage
from backend.wake_word import (
    AssistantState,
    WakeWordStateMachine,
    build_wake_machine,
    LEGACY_CONFIG_WAKE_KEYS,
    WAKE_WORD_SETTING_KEY,
    default_wake_settings,
    is_call_end_phrase,
    is_openwakeword_available,
    load_shared_wake_settings,
    normalize_wake_settings,
    save_shared_wake_settings,
    wake_settings_from_legacy_config,
    wake_settings_to_config,
)

logger = get_logger("ys_ai.overlay")


def startup_supported() -> bool:
    return sys.platform == "win32"


WAKE_PROMPT_TEXT = "네, 말씀하세요..."
CALL_IDLE_TEXT = "통화 중 — 호출어 없이 말씀하세요. \"대화 끝\"이라고 하면 종료합니다"
WAKE_TIMEOUT_POLL_MS = 500
WAKE_RELISTEN_DELAY_MS = 350
WAKE_SETTINGS_SYNC_MS = 2000  # pick up wake word changes made in the web UI (shared SQLite)
# Error recovery (Phase 3): hard failures (mic/module/judgment errors) back off
# 1.5s, 3s, 6s ... up to 30s so a broken microphone never makes the loop spin.
WAKE_ERROR_BACKOFF_BASE_MS = 1500
WAKE_ERROR_BACKOFF_MAX_MS = 30000
HARD_RECORDER_ERROR_PREFIXES = ("마이크 접근 실패", "마이크 모듈")

# v1.1 HUD: state theme colours (primary, secondary) shared by the orb, pills and spectrum.
THEME_COLORS: dict[str, tuple[str, str]] = {
    "standby": ("#38BDF8", "#7DD3FC"),  # deep sapphire / ice blue
    "listening": ("#22D3EE", "#34D399"),  # neon cyan -> emerald
    "analyzing": ("#818CF8", "#C084FC"),  # electric violet
    "speaking": ("#2DD4BF", "#5EEAD4"),  # mint-cyan breathing pulse
}
STATE_LABELS = {"standby": "대기", "listening": "청취", "analyzing": "분석", "speaking": "응답"}
SPECTRUM_BANDS = 20
DRAWER_FADE_MS = 220
ISLAND_VISIBLE_MS = 4000
ISLAND_FADE_MS = 350
ISLAND_MAX_WIDTH = 720
# Browser-only / read-only / allowlisted app commands that run as soon as they are judged.
SAFE_AUTO_ACTION_TYPES = ("web_open", "web_search", "query_history", "app_launch")
# Screen vision: describe is read-only and runs at once; a click always asks first.
VISION_ACTION_TYPES = ("vision_describe", "vision_click")
VISION_MAX_WIDTH = 1600  # downscale before upload; Gemini's 0..1000 coordinates don't depend on size
TTS_VOICE_CHOICES = (
    ("sunhi", "선희 — 자연스럽고 또렷한 여성 음성 (기본)"),
    ("injoon", "인준 — 차분하고 신뢰감 있는 남성 음성"),
    ("qwen3", "Qwen3-TTS 로컬 서버 (꺼져 있으면 선희 음성)"),
    ("system", "시스템 기본 음성 (완전 오프라인)"),
)


def visual_state(mode: str, speaking: bool) -> str:
    """Theme key for the orb/HUD. Background wake capture looks like standby (not distracting)."""
    if speaking:
        return "speaking"
    if mode in ("listening", "analyzing"):
        return mode
    return "standby"


def theme_colors(state: str) -> tuple[QColor, QColor]:
    primary, secondary = THEME_COLORS.get(state, THEME_COLORS["standby"])
    return QColor(primary), QColor(secondary)


def spectrum_targets(level: float, t: float, state: str, bands: int = SPECTRUM_BANDS) -> list[float]:
    """Target bar heights (0..1): the real mic level while listening, otherwise a calm
    synthetic shimmer (speaking pulses, analyzing sweeps, standby idles)."""
    out = []
    for i in range(bands):
        x = i / max(1, bands - 1)
        bell = 0.35 + 0.65 * math.exp(-((x - 0.5) ** 2) / 0.08)  # voice energy sits mid-band
        wobble = 0.5 + 0.5 * math.sin(t * 3.1 + i * 0.77) * math.cos(t * 1.7 + i * 0.31)
        if state == "listening":
            value = max(0.04, min(1.0, level * 1.6)) * bell * (0.55 + 0.45 * wobble)
        elif state == "speaking":
            value = (0.25 + 0.35 * abs(math.sin(t * 2.2))) * bell * (0.6 + 0.4 * wobble)
        elif state == "analyzing":
            value = 0.12 + 0.3 * max(0.0, math.sin(t * 4.0 - i * 0.45))
        else:
            value = 0.05 + 0.05 * wobble
        out.append(max(0.0, min(1.0, value)))
    return out


def auto_executable_actions(result: dict[str, Any], enabled: bool) -> list[dict[str, Any]]:
    """Actions to run without a click: only SAFE_AUTO_ACTION_TYPES, only when the setting is on."""
    if not enabled:
        return []
    return [
        a for a in (result.get("actions") or [])
        if isinstance(a, dict)
        and (
            a.get("type") in SAFE_AUTO_ACTION_TYPES
            or (a.get("type") == "pc_control" and is_safe_pc_command((a.get("payload") or {}).get("command", "")))
        )
    ]


def confirm_pc_action(result: dict[str, Any]) -> dict[str, Any] | None:
    """The PC command that needs a spoken "예" first (close window / lock / typing), if any."""
    for a in result.get("actions") or []:
        if isinstance(a, dict) and a.get("type") == "pc_control":
            if not is_safe_pc_command((a.get("payload") or {}).get("command", "")):
                return a
    return None


WAKE_ENGINE_LABELS = (
    ("transcript", "음성 인식(STT) 전사 방식 — 기본"),
    ("openwakeword", "openWakeWord 오프라인 ONNX (선택 설치 필요)"),
    ("auto", "자동 (openWakeWord 설치 시 오프라인, 아니면 전사)"),
)


def get_data_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DATA_ROOT = get_data_root()
CONFIG_PATH = DATA_ROOT / "data" / "config.json"


def load_config(storage: LocalStorage | None = None) -> dict[str, Any]:
    """Overlay settings from config.json; wake word fields from SQLite when ``storage`` is given.

    SQLite settings["wake_word"] is the single source of truth shared with the web app.
    The first run migrates config.json's wakeWord* keys into it once.
    """
    defaults = {
        "engine": "local",
        "ollamaModel": "gemma3",
        "geminiApiKey": "",
        "groqApiKey": "",
        "micDeviceIndex": None,
        "ttsEnabled": True,
        "ttsVoice": DEFAULT_TTS_VOICE,
        "autoExecuteSafeCommands": True,
        "freeRoam": False,
        "wakeWordEnabled": False,
        "wakeWords": list(default_wake_settings()["wakeWords"]),
        "wakeWordSensitivity": default_wake_settings()["sensitivity"],
        "wakeWordEngine": default_wake_settings()["engine"],
    }
    saved: dict[str, Any] = {}
    try:
        if CONFIG_PATH.exists():
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            saved = loaded if isinstance(loaded, dict) else {}
            defaults.update(saved)
    except Exception:
        pass
    if storage is not None:
        try:
            defaults.update(wake_settings_to_config(load_shared_wake_settings(storage, saved)))
        except Exception:
            pass  # SQLite unavailable: keep config.json values for this session
    return defaults


def save_config(cfg: dict[str, Any], storage: LocalStorage | None = None) -> None:
    """General settings -> config.json; wake word fields -> SQLite (shared with the web app)."""
    to_write = dict(cfg)
    if storage is not None:
        try:
            save_shared_wake_settings(storage, wake_settings_from_legacy_config(cfg))
            for cfg_key in LEGACY_CONFIG_WAKE_KEYS.values():
                to_write.pop(cfg_key, None)  # SQLite is the source of truth now
        except Exception:
            pass
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")


def open_google_calendar(payload: dict[str, Any], fallback_title: str) -> None:
    try:
        start = datetime.fromisoformat(payload.get("datetime", ""))
    except ValueError:
        start = datetime.now() + timedelta(hours=1)
    end = start + timedelta(hours=1)
    fmt = "%Y%m%dT%H%M%S"
    params = urllib.parse.urlencode(
        {
            "action": "TEMPLATE",
            "text": payload.get("title") or fallback_title or "새 일정",
            "dates": f"{start.strftime(fmt)}/{end.strftime(fmt)}",
            "details": payload.get("description") or "",
        }
    )
    webbrowser.open(f"https://calendar.google.com/calendar/render?{params}")


def open_gmail_draft(payload: dict[str, Any], fallback_title: str) -> None:
    params = urllib.parse.urlencode(
        {
            "view": "cm",
            "fs": "1",
            "to": payload.get("to") or "",
            "su": payload.get("subject") or fallback_title or "메일 초안",
            "body": payload.get("body") or "",
        }
    )
    webbrowser.open(f"https://mail.google.com/mail/?{params}")


class WorkerSignals(QObject):
    audio_level = Signal(float)
    status_text = Signal(str)
    transcript_ready = Signal(str)
    judgment_ready = Signal(dict)
    error_text = Signal(str)
    recording_done = Signal()
    tts_started = Signal()
    tts_finished = Signal()
    offline_wake = Signal(object, bytes)  # (WakeWordMatch, preroll_pcm) from OfflineWakeListener
    offline_error = Signal(str)
    timer_fired = Signal(dict)  # TimerManager callback (runs on a timer thread)
    vision_ready = Signal(dict)  # screen describe / locate result from the Gemini worker


# ---------------------------------------------------------------------------
# Windows global hotkeys (user32.RegisterHotKey + QAbstractNativeEventFilter)
# ---------------------------------------------------------------------------

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
VK_W = 0x57
VK_J = 0x4A

HOTKEY_LISTEN = 1  # Ctrl+Alt+Space: start/stop voice capture
HOTKEY_WAKE = 2  # Ctrl+Alt+W: wake word standby ON/OFF
GLOBAL_HOTKEYS = (
    (HOTKEY_LISTEN, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE, "Ctrl+Alt+Space"),
    (HOTKEY_WAKE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_W, "Ctrl+Alt+W"),
)
# Tried when another program already owns the first choice.
HOTKEY_FALLBACKS = {HOTKEY_LISTEN: (VK_J, "Ctrl+Alt+J")}


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    """System-wide hotkeys without extra packages.

    On non-Windows platforms (e.g. the Ubuntu CI) everything is a silent no-op.
    A hotkey already taken by another app moves to its HOTKEY_FALLBACKS key; if that is
    taken too it is reported in ``failed``. It never raises.
    """

    def __init__(self, on_hotkey, user32: Any = None, platform: str | None = None):
        super().__init__()
        self.on_hotkey = on_hotkey
        self.registered: list[int] = []
        self.failed: list[str] = []
        self.labels = {hotkey_id: label for hotkey_id, _mods, _vk, label in GLOBAL_HOTKEYS}
        self.enabled = (platform or sys.platform) == "win32"
        self._user32 = user32
        if self.enabled and self._user32 is None:
            try:
                import ctypes

                self._user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            except Exception:
                self.enabled = False

    def register_all(self) -> list[str]:
        if not self.enabled:
            return []
        for hotkey_id, modifiers, vk, label in GLOBAL_HOTKEYS:
            choices = [(vk, label)]
            if hotkey_id in HOTKEY_FALLBACKS:
                choices.append(HOTKEY_FALLBACKS[hotkey_id])
            for choice_vk, choice_label in choices:
                try:
                    ok = bool(self._user32.RegisterHotKey(None, hotkey_id, modifiers, choice_vk))
                except Exception:
                    ok = False
                if ok:
                    self.registered.append(hotkey_id)
                    self.labels[hotkey_id] = choice_label
                    break
            else:
                self.failed.append(label)
        return self.failed

    def unregister_all(self) -> None:
        if not self.enabled:
            return
        for hotkey_id in self.registered:
            try:
                self._user32.UnregisterHotKey(None, hotkey_id)
            except Exception:
                pass
        self.registered.clear()

    def handle_message(self, message_id: int, wparam: int) -> bool:
        if message_id != WM_HOTKEY or wparam not in self.registered:
            return False
        self.on_hotkey(int(wparam))
        return True

    def nativeEventFilter(self, eventType, message):  # noqa: N802 - Qt override
        if not self.enabled or not self.registered:
            return False, 0
        try:
            if bytes(eventType) not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                return False, 0
            import ctypes.wintypes

            msg = ctypes.wintypes.MSG.from_address(int(message))
            if self.handle_message(int(msg.message), int(msg.wParam)):
                return True, 0
        except Exception:
            pass
        return False, 0


def wake_settings_from_config(config: dict[str, Any]) -> dict[str, Any]:
    """Map overlay config.json keys onto the shared wake word settings schema."""
    return {
        "enabled": bool(config.get("wakeWordEnabled", False)),
        "wakeWords": config.get("wakeWords") or default_wake_settings()["wakeWords"],
        "sensitivity": config.get("wakeWordSensitivity", default_wake_settings()["sensitivity"]),
        "prefixOnly": bool(config.get("wakeWordPrefixOnly", True)),
        "engine": config.get("wakeWordEngine", default_wake_settings()["engine"]),
    }


def build_overlay_wake_machine(
    config: dict[str, Any],
    force_transcript: bool = False,
) -> WakeWordStateMachine:
    settings, _ = normalize_wake_settings(wake_settings_from_config(config))
    if settings is None:  # corrupted config.json -> fall back to defaults, keep ON/OFF flag
        settings = {**default_wake_settings(), "enabled": bool(config.get("wakeWordEnabled", False))}
    if force_transcript:
        settings = {**settings, "engine": "transcript"}
    return build_wake_machine(settings)


class SettingsDialog(QDialog):
    def __init__(self, config: dict[str, Any], parent: QWidget | None = None,
                 hud: dict[str, Any] | None = None, persona: str = DEFAULT_PERSONA, call_mode: bool = False):
        super().__init__(parent)
        self.hud = load_hud_config(hud)
        self.setWindowTitle("YS AI 설정")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(410)
        self.setStyleSheet(
            """
            QDialog {
                background-color: #10141d;
                color: #f1f5f9;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
            }
            QLabel { color: #94a3b8; font-size: 12px; font-weight: 500; }
            QComboBox, QLineEdit {
                background-color: #181e2b;
                color: #f8fafc;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 10px;
                padding: 8px 12px;
                font-size: 13px;
            }
            QComboBox:focus, QLineEdit:focus { border: 1px solid #38bdf8; }
            QPushButton {
                background-color: #1e293b;
                color: #e2e8f0;
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 10px;
                padding: 8px 18px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #273549; }
            QPushButton#primaryBtn {
                background-color: #38bdf8;
                color: #090d16;
                border: none;
            }
            QPushButton#primaryBtn:hover { background-color: #7dd3fc; }
            """
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 18)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(
            "QTabWidget::pane { border: none; } "
            "QTabBar::tab { background: #181e2b; color: #94a3b8; padding: 7px 16px; border-radius: 9px; margin-right: 4px; } "
            "QTabBar::tab:selected { background: #273549; color: #f8fafc; }"
        )
        outer.addWidget(self.tabs)
        general = QWidget()
        layout = QVBoxLayout(general)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(10)
        scroll = QScrollArea()  # the list is taller than a small or 125%-scaled screen
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; } "
            "QScrollBar:vertical { background: transparent; width: 8px; } "
            "QScrollBar::handle:vertical { background: #334155; border-radius: 4px; min-height: 30px; } "
            "QScrollBar::add-line, QScrollBar::sub-line { height: 0; } "
            "QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }"
        )
        general.setObjectName("generalTab")
        general.setStyleSheet("#generalTab { background: transparent; }")
        scroll.setWidget(general)
        self.tabs.addTab(scroll, "일반")
        self.tabs.addTab(self._build_hud_tab(), "HUD 꾸미기")

        layout.addWidget(QLabel("페르소나 (고르면 목소리와 HUD 테마도 함께 바뀝니다)"))
        self.persona_combo = QComboBox()
        for key, item in PERSONAS.items():
            self.persona_combo.addItem(item["label"], key)
        self.persona_combo.setCurrentIndex(self.persona_combo.findData(resolve_persona(persona)))
        self.persona_combo.currentIndexChanged.connect(self._on_persona_changed)
        layout.addWidget(self.persona_combo)

        layout.addWidget(QLabel("마이크 입력 장치 (음성인식이 안 될 때 변경해 보세요)"))
        self.mic_combo = QComboBox()
        self.mic_combo.addItem("시스템 기본 마이크 (자동)", None)
        for dev in list_input_devices():
            suffix = " [기본]" if dev["isDefault"] else ""
            self.mic_combo.addItem(f"{dev['name']} ({dev['samplerate']}Hz){suffix}", dev["index"])
        cur_mic = config.get("micDeviceIndex")
        mic_idx = self.mic_combo.findData(cur_mic)
        if mic_idx >= 0:
            self.mic_combo.setCurrentIndex(mic_idx)
        layout.addWidget(self.mic_combo)

        layout.addWidget(QLabel("음성인식(STT) 고성능 옵션 — Groq API Key (선택 · 무료 Whisper v3)"))
        self.groq_input = QLineEdit(config.get("groqApiKey", ""))
        self.groq_input.setEchoMode(QLineEdit.Password)
        self.groq_input.setPlaceholderText("gsk_... (비워두면 무료 Google 한국어 음성인식 사용)")
        layout.addWidget(self.groq_input)

        layout.addWidget(QLabel("내용 판단 엔진 (모두 무료)"))
        self.engine_combo = QComboBox()
        self.engine_combo.addItem("로컬 한국어 판단 엔진 (무료 · 즉시 동작)", "local")
        self.engine_combo.addItem("Ollama 로컬 LLM (무료 · 완전 오프라인)", "ollama")
        self.engine_combo.addItem("Google Gemini 3.5 Flash (무료 티어 API)", "gemini")
        idx = self.engine_combo.findData(config.get("engine", "local"))
        if idx >= 0:
            self.engine_combo.setCurrentIndex(idx)
        layout.addWidget(self.engine_combo)

        layout.addWidget(QLabel("Ollama 모델명 (Ollama 선택 시)"))
        self.ollama_input = QLineEdit(config.get("ollamaModel", "gemma3"))
        layout.addWidget(self.ollama_input)

        layout.addWidget(QLabel("Google Gemini API Key (Gemini 선택 시)"))
        self.gemini_input = QLineEdit(config.get("geminiApiKey", ""))
        self.gemini_input.setEchoMode(QLineEdit.Password)
        self.gemini_input.setPlaceholderText("AIza... (비워두면 로컬 엔진 사용)")
        layout.addWidget(self.gemini_input)

        # Wake word (Phase 2)
        self.wake_check = QCheckBox("호출어 대기 활성화 (켜면 마이크가 계속 호출어를 기다립니다)")
        self.wake_check.setStyleSheet("QCheckBox { color: #e2e8f0; font-size: 12px; padding-top: 6px; }")
        self.wake_check.setChecked(bool(config.get("wakeWordEnabled", False)))
        layout.addWidget(self.wake_check)

        self.call_check = QCheckBox("연속 통화 모드 (호출어 없이 계속 대화 · 앱을 끄면 꺼집니다)")
        self.call_check.setStyleSheet("QCheckBox { color: #e2e8f0; font-size: 12px; padding-top: 6px; }")
        self.call_check.setChecked(call_mode)
        layout.addWidget(self.call_check)

        layout.addWidget(QLabel("호출어 목록 (쉼표로 구분 · 2글자 이상)"))
        words = config.get("wakeWords") or default_wake_settings()["wakeWords"]
        self.wake_words_input = QLineEdit(", ".join(words))
        self.wake_words_input.setPlaceholderText("자비스, 헤이 자비스")
        layout.addWidget(self.wake_words_input)

        layout.addWidget(QLabel("호출어 민감도 (0.0 엄격 ~ 1.0 관대)"))
        self.wake_sensitivity = QDoubleSpinBox()
        self.wake_sensitivity.setRange(0.0, 1.0)
        self.wake_sensitivity.setSingleStep(0.05)
        self.wake_sensitivity.setDecimals(2)
        self.wake_sensitivity.setValue(
            float(config.get("wakeWordSensitivity", default_wake_settings()["sensitivity"]))
        )
        self.wake_sensitivity.setStyleSheet(
            "QDoubleSpinBox { background-color: #181e2b; color: #f8fafc; "
            "border: 1px solid rgba(255, 255, 255, 24); border-radius: 10px; padding: 6px 10px; }"
        )
        layout.addWidget(self.wake_sensitivity)

        # Wake word engine (Phase 3)
        oww_ready = is_openwakeword_available()
        layout.addWidget(QLabel("호출어 엔진"))
        self.wake_engine_combo = QComboBox()
        for value, label in WAKE_ENGINE_LABELS:
            self.wake_engine_combo.addItem(label, value)
        engine_idx = self.wake_engine_combo.findData(config.get("wakeWordEngine", "transcript"))
        if engine_idx >= 0:
            self.wake_engine_combo.setCurrentIndex(engine_idx)
        layout.addWidget(self.wake_engine_combo)
        self.wake_engine_note = QLabel(
            "openWakeWord 설치됨 — 오프라인으로 호출어를 감지합니다 (영어 'hey jarvis' 모델)."
            if oww_ready
            else "openWakeWord 미설치 — 오프라인 엔진을 골라도 전사 방식으로 자동 전환됩니다. "
            "(pip install openwakeword onnxruntime)"
        )
        self.wake_engine_note.setWordWrap(True)
        self.wake_engine_note.setStyleSheet("color: #64748b; font-size: 11px;")
        layout.addWidget(self.wake_engine_note)

        # v1.1: neural voice + instant safe commands
        layout.addWidget(QLabel("응답 목소리 (신경망 음성은 인터넷 연결 필요 · 실패 시 시스템 음성)"))
        self.voice_combo = QComboBox()
        for value, label in TTS_VOICE_CHOICES:
            self.voice_combo.addItem(label, value)
        voice_idx = self.voice_combo.findData(resolve_tts_voice(config.get("ttsVoice")))
        if voice_idx >= 0:
            self.voice_combo.setCurrentIndex(voice_idx)
        layout.addWidget(self.voice_combo)

        layout.addWidget(QLabel("Qwen3-TTS 서버 주소 (Qwen3 음성 선택 시)"))
        self.qwen3_url_input = QLineEdit(config.get("qwen3TtsUrl") or "")
        self.qwen3_url_input.setPlaceholderText(DEFAULT_QWEN3_TTS_URL)
        layout.addWidget(self.qwen3_url_input)

        self.auto_exec_check = QCheckBox("안전한 명령 바로 실행 (사이트 열기 · 웹 검색 · 내 기록 조회)")
        self.auto_exec_check.setStyleSheet("QCheckBox { color: #e2e8f0; font-size: 12px; padding-top: 6px; }")
        self.auto_exec_check.setChecked(bool(config.get("autoExecuteSafeCommands", True)))
        layout.addWidget(self.auto_exec_check)
        layout.setContentsMargins(0, 10, 10, 0)  # room for the scroll bar
        scroll.setMinimumWidth(general.minimumSizeHint().width() + 10)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 8, 0, 0)
        btn_row.addStretch()
        cancel_btn = QPushButton("취소")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("저장")
        save_btn.setObjectName("primaryBtn")
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        outer.addLayout(btn_row)

    # ------------------------------------------------------------------ v2 HUD tab

    def _build_hud_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(10)
        theme = self.hud["theme"]

        layout.addWidget(QLabel("아바타"))
        self.avatar_combo = QComboBox()
        for value, label in zip(AVATAR_MODES, ("2D 오브 (기본)", "3D 홀로그램 코어")):
            self.avatar_combo.addItem(label, value)
        self.avatar_combo.setCurrentIndex(max(0, self.avatar_combo.findData(self.hud["avatarMode"])))
        layout.addWidget(self.avatar_combo)

        layout.addWidget(QLabel("테마 프리셋"))
        self.preset_combo = QComboBox()
        for key, label in zip(THEME_PRESETS, ("Cyber Cyan", "Stark Gold", "Emerald", "Obsidian")):
            self.preset_combo.addItem(label, key)
        self.preset_combo.setCurrentIndex(max(0, self.preset_combo.findData(theme["preset"])))
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        layout.addWidget(self.preset_combo)

        layout.addWidget(QLabel("색상 (클릭해서 변경)"))
        self.theme_values = {k: theme[k] for k in ("accent", "bg", "border", "text")}
        self.color_buttons: dict[str, QPushButton] = {}
        color_row = QHBoxLayout()
        for token, label in (("accent", "강조"), ("bg", "배경"), ("border", "테두리"), ("text", "글자")):
            btn = QPushButton(label)
            btn.clicked.connect(lambda _=False, t=token: self._pick_color(t))
            self.color_buttons[token] = btn
            color_row.addWidget(btn)
        layout.addLayout(color_row)

        layout.addWidget(QLabel("패널 불투명도 (0.40 ~ 1.00)"))
        self.opacity_spin = QDoubleSpinBox()
        self.opacity_spin.setRange(0.4, 1.0)
        self.opacity_spin.setSingleStep(0.02)
        self.opacity_spin.setDecimals(2)
        self.opacity_spin.setValue(float(theme["opacity"]))
        self.opacity_spin.setStyleSheet(
            "QDoubleSpinBox { background-color: #181e2b; color: #f8fafc; "
            "border: 1px solid rgba(255, 255, 255, 24); border-radius: 10px; padding: 6px 10px; }"
        )
        self.opacity_spin.valueChanged.connect(self._refresh_preview)
        layout.addWidget(self.opacity_spin)

        self.preview = QFrame()
        self.preview.setObjectName("glassShell")
        self.preview.setFixedHeight(54)
        prev_row = QHBoxLayout(self.preview)
        prev_row.addWidget(QLabel("미리보기 · YS AI"))
        prev_row.addStretch()
        prev_btn = QPushButton("실행")
        prev_btn.setObjectName("accentBtn")
        prev_row.addWidget(prev_btn)
        layout.addWidget(self.preview)

        layout.addWidget(QLabel("위젯 (체크해서 표시 · ↑↓로 순서 변경)"))
        self.widget_list = QListWidget()
        self.widget_list.setFixedHeight(118)
        self.widget_list.setStyleSheet(
            "QListWidget { background: #181e2b; color: #f8fafc; border-radius: 10px; padding: 4px; }"
        )
        labels = dict(zip(WIDGET_TYPES, ("시계", "시스템 상태 (CPU · RAM · 배터리)", "빠른 실행 버튼", "오늘 지출 요약")))
        for widget in self.hud["widgets"]:
            item = QListWidgetItem(labels[widget["type"]])
            item.setData(Qt.UserRole, widget["type"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if widget["enabled"] else Qt.Unchecked)
            self.widget_list.addItem(item)
        layout.addWidget(self.widget_list)
        move_row = QHBoxLayout()
        move_row.addStretch()
        for text, delta in (("↑", -1), ("↓", 1)):
            btn = QPushButton(text)
            btn.clicked.connect(lambda _=False, d=delta: self._move_widget(d))
            move_row.addWidget(btn)
        layout.addLayout(move_row)
        layout.addStretch()

        self._refresh_preview()
        return tab

    def _on_persona_changed(self) -> None:
        """Preselect the persona's voice and theme; both stay editable before saving."""
        persona = PERSONAS[self.persona_combo.currentData()]
        self.voice_combo.setCurrentIndex(self.voice_combo.findData(persona["voice"]))
        self.preset_combo.setCurrentIndex(self.preset_combo.findData(persona["themePreset"]))
        self._on_preset_changed()  # also when the preset is the same but its colours were edited

    def _on_preset_changed(self) -> None:
        preset = THEME_PRESETS[self.preset_combo.currentData()]
        self.theme_values = {k: preset[k] for k in self.theme_values}
        self.opacity_spin.setValue(float(preset["opacity"]))
        self._refresh_preview()

    def _pick_color(self, token: str) -> None:
        color = QColorDialog.getColor(QColor(self.theme_values[token]), self, "색상 선택")
        if color.isValid():
            self.theme_values[token] = color.name().upper()
            self._refresh_preview()

    def _move_widget(self, delta: int) -> None:
        row = self.widget_list.currentRow()
        target = row + delta
        if row < 0 or not 0 <= target < self.widget_list.count():
            return
        self.widget_list.insertItem(target, self.widget_list.takeItem(row))
        self.widget_list.setCurrentRow(target)

    def _refresh_preview(self) -> None:
        for token, btn in self.color_buttons.items():
            value = self.theme_values[token]
            fg = "#06101c" if QColor(value).lightness() > 140 else "#f8fafc"
            btn.setStyleSheet(f"QPushButton {{ background: {value}; color: {fg}; border-radius: 9px; }}")
        self.preview.setStyleSheet(DRAWER_STYLE.substitute(theme_css(self._theme_payload())))

    def _theme_payload(self) -> dict[str, Any]:
        return {
            "preset": self.preset_combo.currentData(),
            **self.theme_values,
            "opacity": round(float(self.opacity_spin.value()), 2),
        }

    def get_hud_values(self) -> dict[str, Any]:
        widgets = []
        for i in range(self.widget_list.count()):
            item = self.widget_list.item(i)
            widgets.append({"type": item.data(Qt.UserRole), "enabled": item.checkState() == Qt.Checked, "order": i})
        return {"theme": self._theme_payload(), "widgets": widgets, "avatarMode": self.avatar_combo.currentData()}

    def _wake_payload(self) -> dict[str, Any]:
        words = [w.strip() for w in self.wake_words_input.text().split(",") if w.strip()]
        return {
            "enabled": self.wake_check.isChecked(),
            "wakeWords": words,
            "sensitivity": round(float(self.wake_sensitivity.value()), 2),
            "engine": self.wake_engine_combo.currentData(),
        }

    def accept(self) -> None:
        settings, error = normalize_wake_settings(self._wake_payload())
        if settings is None:
            QMessageBox.warning(self, "호출어 설정 오류", error)
            return
        super().accept()

    def get_values(self) -> dict[str, Any]:
        settings, _ = normalize_wake_settings(self._wake_payload())
        settings = settings or default_wake_settings()
        return {
            "micDeviceIndex": self.mic_combo.currentData(),
            "groqApiKey": self.groq_input.text().strip(),
            "engine": self.engine_combo.currentData(),
            "ollamaModel": self.ollama_input.text().strip() or "gemma3",
            "geminiApiKey": self.gemini_input.text().strip(),
            "ttsVoice": resolve_tts_voice(self.voice_combo.currentData()),
            "qwen3TtsUrl": self.qwen3_url_input.text().strip(),
            "autoExecuteSafeCommands": self.auto_exec_check.isChecked(),
            "wakeWordEnabled": settings["enabled"],
            "wakeWords": settings["wakeWords"],
            "wakeWordSensitivity": settings["sensitivity"],
            "wakeWordEngine": settings["engine"],
        }


class SpectrumVisualizer(QWidget):
    """20-band neon EQ bars replacing the old flat progress bar.

    Listening: driven by the real mic level. Otherwise a calm synthetic shimmer in the
    current theme colour. Bars rise fast and fall slowly like a hardware meter.
    """

    def __init__(self, bands: int = SPECTRUM_BANDS, parent: QWidget | None = None):
        super().__init__(parent)
        self.bands = bands
        self.values = [0.0] * bands
        self.level = 0.0
        self.state = "standby"
        self._t = 0.0
        self.setFixedHeight(34)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)
        self._timer.start(33)

    def set_level(self, level: float) -> None:
        self.level = max(0.0, min(1.0, float(level)))

    def set_state(self, state: str) -> None:
        self.state = state if state in THEME_COLORS else "standby"
        if self.state != "listening":
            self.level = 0.0

    def _step(self) -> None:
        if not self.isVisible():
            return
        self._t += 0.033
        targets = spectrum_targets(self.level, self._t, self.state, self.bands)
        for i, target in enumerate(targets):
            current = self.values[i]
            self.values[i] = current + (target - current) * (0.55 if target > current else 0.12)
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        c1, c2 = theme_colors(self.state)
        w, h = float(self.width()), float(self.height())
        gap = 3.0
        bar_w = max(2.0, (w - gap * (self.bands - 1)) / self.bands)
        for i, value in enumerate(self.values):
            bh = max(2.0, value * (h - 4))
            x = i * (bar_w + gap)
            rect = QRectF(x, h - bh, bar_w, bh)
            grad = QLinearGradient(rect.left(), rect.bottom(), rect.left(), rect.top())
            grad.setColorAt(0.0, QColor(c1.red(), c1.green(), c1.blue(), 150))
            grad.setColorAt(1.0, QColor(c2.red(), c2.green(), c2.blue(), 245))
            painter.setPen(Qt.NoPen)
            painter.setBrush(grad)
            painter.drawRoundedRect(rect, bar_w / 2.4, bar_w / 2.4)
            # faint reflection baseline glow
            painter.setBrush(QColor(c1.red(), c1.green(), c1.blue(), 28))
            painter.drawRoundedRect(QRectF(x, h - 2, bar_w, 2), 1, 1)


HOLO_RINGS = ((math.pi / 2, 0.0), (math.pi / 2, math.pi / 2), (0.35, 0.0))  # 3-axis orbit tilts


def paint_holo_avatar(painter: QPainter, cx: float, cy: float, radius: float, t: float,
                      energy: float, c1: QColor, c2: QColor) -> None:
    """Voice-reactive 3D hologram core: a rotating icosahedron inside three orbit rings.

    12 vertices / 30 edges projected with QPainter only (no 3D engine, no extra package).
    Nearer edges are brighter, so depth reads without any z-buffer.
    """

    def rgba(c: QColor, a: float) -> QColor:
        return QColor(c.red(), c.green(), c.blue(), int(max(0, min(255, a))))

    spin_x, spin_y = t * 0.55, t * (0.8 + energy * 1.4)
    for k, (tilt_x, tilt_y) in enumerate(HOLO_RINGS):
        ring = [rotate_point(p, spin_x * 0.3, spin_y * 0.25 + k) for p in orbit_ring(tilt_x, tilt_y)]
        pts = [project_point(p, cx, cy, radius * 1.2) for p in ring]
        for (x1, y1, d1), (x2, y2, d2) in zip(pts, pts[1:]):
            painter.setPen(QPen(rgba(c2, 40 + 110 * (d1 + d2) / 2), 1.1))
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    scale = radius * (0.82 + energy * 0.25)
    verts = [project_point(rotate_point(v, spin_x, spin_y), cx, cy, scale) for v in ICOSA_VERTICES]
    for i, j in sorted(ICOSA_EDGES, key=lambda e: verts[e[0]][2] + verts[e[1]][2]):  # far edges first
        (x1, y1, d1), (x2, y2, d2) = verts[i], verts[j]
        depth = (d1 + d2) / 2
        pen = QPen(rgba(c1, 60 + 170 * depth + energy * 40), 0.9 + 1.4 * depth)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    painter.setPen(Qt.NoPen)
    for x, y, d in verts:
        painter.setBrush(rgba(c2, 90 + 160 * d))
        r = 1.4 + 2.0 * d
        painter.drawEllipse(QRectF(x - r, y - r, r * 2, r * 2))


# v2: drawer chrome follows the HUD theme tokens (backend.hud_config.theme_css fills $names).
DRAWER_STYLE = Template(
    """
    #glassShell {
        background-color: qlineargradient(x1:0, y1:0, x2:0, y2:1,
            stop:0 $bg_top, stop:1 $bg_bottom);
        border: 1px solid $border;
        border-radius: 22px;
    }
    QLabel {
        color: $text;
        font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
    }
    QLineEdit {
        background-color: rgba(255, 255, 255, 9);
        color: $text;
        border: 1px solid rgba(148, 163, 184, 40);
        border-radius: 13px;
        padding: 9px 13px;
        font-size: 13px;
    }
    QLineEdit:focus {
        background-color: $accent_soft;
        border: 1px solid $accent_line;
    }
    QPushButton {
        background-color: rgba(255, 255, 255, 10);
        color: #e2e8f0;
        border: 1px solid rgba(148, 163, 184, 38);
        border-radius: 11px;
        padding: 6px 11px;
        font-size: 12px;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: $accent_soft;
        border: 1px solid $accent_line;
        color: #ffffff;
    }
    QPushButton#iconBtn {
        border-radius: 14px;
        padding: 0px;
        font-size: 13px;
        color: #94a3b8;
        background-color: rgba(255, 255, 255, 7);
        border: none;
    }
    QPushButton#iconBtn:hover {
        background-color: $accent_soft;
        color: #ffffff;
    }
    QPushButton#accentBtn {
        background-color: $accent;
        color: #06101c;
        border: none;
        border-radius: 12px;
        font-weight: 800;
    }
    QPushButton#accentBtn:hover {
        border: 1px solid rgba(255, 255, 255, 160);
    }
    QFrame#hudWidget {
        background: rgba(255, 255, 255, 6);
        border: 1px solid rgba(148, 163, 184, 30);
        border-radius: 11px;
    }
    QScrollArea { background: transparent; border: none; }
    QScrollBar:vertical { background: transparent; width: 6px; margin: 2px; }
    QScrollBar::handle:vertical { background: rgba(148, 163, 184, 70); border-radius: 3px; min-height: 24px; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
    """
)
WIDGET_REFRESH_MS = 1000  # clock every tick; stats every 3rd, expenses every 10th


class SleekGlassDrawer(QWidget):
    """Layered dark-glass HUD drawer docked beside the orb (v1.1 redesign)."""

    command_submitted = Signal(str)
    mic_toggled = Signal()
    action_triggered = Signal(dict)
    settings_requested = Signal()

    SAMPLES = [
        ("유튜브", "유튜브 켜줘"),
        ("일정", "내일 오후 3시에 팀 디자인 미팅 일정 잡아줘"),
        ("타이머", "10분 타이머 맞춰줘"),
        ("지출 조회", "오늘 지출 얼마야?"),
    ]

    PILL_STYLE = (
        "color: {fg}; background: {bg}; border: 1px solid {border}; border-radius: 9px; "
        "padding: 2px 8px; font-size: 10px; font-weight: 700;"
    )

    def __init__(self, expense_provider: Callable[[], dict[str, Any]] | None = None):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(396)
        self.visual_state = "standby"
        self.expense_provider = expense_provider
        self._action_buttons: dict[str, QPushButton] = {}
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(DRAWER_FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._build_ui()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        # Soft fade-in every time the drawer opens.
        self._fade.stop()
        self.setWindowOpacity(0.0)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()
        super().showEvent(event)
        self._widget_ticks = 0  # show fresh numbers (e.g. an expense just logged) on open
        self._refresh_widgets()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)

        self.container = QFrame()
        self.container.setObjectName("glassShell")

        shadow = QGraphicsDropShadowEffect(self.container)
        shadow.setBlurRadius(34)
        shadow.setOffset(0, 12)
        shadow.setColor(QColor(2, 6, 23, 170))
        self.container.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(18, 14, 18, 18)
        layout.setSpacing(11)

        # Top status bar: title + state / wake / voice pills
        header = QHBoxLayout()
        header.setSpacing(6)
        title = QLabel("YS AI")
        title.setStyleSheet("color: #f8fafc; font-weight: 800; font-size: 15px; letter-spacing: 1.2px;")
        header.addWidget(title)
        header.addSpacing(4)

        self.state_pill = QLabel()
        self.wake_pill = QLabel()
        self.voice_pill = QLabel()
        for pill in (self.state_pill, self.wake_pill, self.voice_pill):
            header.addWidget(pill)
        header.addStretch()

        cfg_btn = QPushButton("⚙")
        cfg_btn.setObjectName("iconBtn")
        cfg_btn.setFixedSize(28, 28)
        cfg_btn.setToolTip("마이크 · 엔진 · 목소리 설정")
        cfg_btn.clicked.connect(self.settings_requested.emit)
        header.addWidget(cfg_btn)

        hide_btn = QPushButton("—")
        hide_btn.setObjectName("iconBtn")
        hide_btn.setFixedSize(28, 28)
        hide_btn.setToolTip("패널 접기")
        hide_btn.clicked.connect(self.hide)
        header.addWidget(hide_btn)
        layout.addLayout(header)

        # Thin luminous divider
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 rgba(56,189,248,0), "
            "stop:0.5 rgba(56,189,248,110), stop:1 rgba(56,189,248,0)); border: none;"
        )
        layout.addWidget(divider)

        # Status line + live spectrum
        self.status_label = QLabel("오브를 클릭해 말씀하거나 아래에 입력하세요")
        self.status_label.setStyleSheet("color: #94a3b8; font-size: 12px;")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.spectrum = SpectrumVisualizer()
        layout.addWidget(self.spectrum)

        # Input row
        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("명령 입력 후 Enter…  예) 유튜브 켜줘")
        self.input_box.returnPressed.connect(self._submit_text)
        input_row.addWidget(self.input_box, 1)

        self.mic_btn = QPushButton("음성")
        self.mic_btn.setFixedHeight(36)
        self.mic_btn.setMinimumWidth(56)
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        input_row.addWidget(self.mic_btn)

        send_btn = QPushButton("실행")
        send_btn.setObjectName("accentBtn")
        send_btn.setFixedHeight(36)
        send_btn.setMinimumWidth(54)
        send_btn.clicked.connect(self._submit_text)
        input_row.addWidget(send_btn)
        layout.addLayout(input_row)

        # Conversation & action cards
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setMaximumHeight(320)
        self.result_host = QWidget()
        self.result_host.setStyleSheet("background: transparent;")
        self.result_layout = QVBoxLayout(self.result_host)
        self.result_layout.setContentsMargins(0, 2, 2, 2)
        self.result_layout.setSpacing(10)
        self.scroll.setWidget(self.result_host)
        layout.addWidget(self.scroll)

        # v2 custom widget slots (clock / system stats / quick buttons / today's expenses)
        self.widget_layout = QVBoxLayout()
        self.widget_layout.setSpacing(6)
        layout.addLayout(self.widget_layout)
        self._widget_labels: dict[str, QLabel] = {}
        self._widget_ticks = 0
        self._widget_timer = QTimer(self)
        self._widget_timer.timeout.connect(self._refresh_widgets)

        defaults = default_hud_config()
        self.apply_theme(defaults["theme"])
        self.set_widgets(defaults["widgets"])
        self.set_visual_state("standby")
        self.set_wake_pill(False)
        self.set_voice_pill(DEFAULT_TTS_VOICE)
        self._show_empty()
        outer.addWidget(self.container)

    # ------------------------------------------------------------------ v2 theme / widgets

    def apply_theme(self, theme: dict[str, Any]) -> None:
        self.container.setStyleSheet(DRAWER_STYLE.substitute(theme_css(theme)))

    def set_widgets(self, widgets: list[dict[str, Any]]) -> None:
        """Rebuild the bottom slots: enabled widgets only, in their saved order."""
        while self.widget_layout.count():
            w = self.widget_layout.takeAt(0).widget()
            if w is not None:
                w.setParent(None)  # vanish now, not at the next deferred-delete pass
                w.deleteLater()
        self._widget_labels = {}
        for item in widgets:
            if item.get("enabled"):
                self.widget_layout.addWidget(self._make_widget(item["type"]))
        self._widget_ticks = 0
        self._refresh_widgets()
        if self._widget_labels:
            self._widget_timer.start(WIDGET_REFRESH_MS)
        else:
            self._widget_timer.stop()

    def _make_widget(self, kind: str) -> QFrame:
        frame = QFrame()
        frame.setObjectName("hudWidget")
        row = QHBoxLayout(frame)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(6)
        if kind == "quick_buttons":
            for label, sample_text in self.SAMPLES:
                chip = QPushButton(label)
                chip.setToolTip(sample_text)
                chip.setStyleSheet("QPushButton { font-size: 11px; padding: 4px 9px; border-radius: 12px; }")
                chip.clicked.connect(lambda _=False, t=sample_text: self._trigger_sample(t))
                row.addWidget(chip)
            row.addStretch()
            return frame
        label = QLabel()
        label.setStyleSheet("font-size: 12px; border: none; background: transparent;")
        row.addWidget(label)
        self._widget_labels[kind] = label
        return frame

    def _refresh_widgets(self) -> None:
        if not self.isVisible():
            return
        tick = self._widget_ticks
        self._widget_ticks += 1
        labels = self._widget_labels
        if "clock" in labels:
            labels["clock"].setText(datetime.now().strftime("🕒 %H:%M:%S  ·  %m월 %d일"))
        if "system_stats" in labels and tick % 3 == 0:
            labels["system_stats"].setText("💻 " + format_system_stats(get_system_stats()))
        if "recent_expenses" in labels and tick % 10 == 0:
            try:
                summary = self.expense_provider() if self.expense_provider else {}
            except Exception:  # a locked / malformed CSV must never break the HUD
                summary = {}
            labels["recent_expenses"].setText("💳 " + format_expense_summary(summary))

    # ------------------------------------------------------------------ pills / state

    def _pill(self, label: QLabel, text: str, color: QColor, active: bool = True) -> None:
        r, g, b = color.red(), color.green(), color.blue()
        label.setText(text)
        label.setStyleSheet(
            self.PILL_STYLE.format(
                fg=color.name() if active else "#64748b",
                bg=f"rgba({r},{g},{b},{28 if active else 8})",
                border=f"rgba({r},{g},{b},{110 if active else 30})",
            )
        )

    def set_visual_state(self, state: str) -> None:
        self.visual_state = state if state in THEME_COLORS else "standby"
        c1, _ = theme_colors(self.visual_state)
        self._pill(self.state_pill, f"● {STATE_LABELS[self.visual_state]}", c1)
        self.spectrum.set_state(self.visual_state)

    def set_wake_pill(self, enabled: bool, call_mode: bool = False) -> None:
        if call_mode:
            self._pill(self.wake_pill, "통화 중", QColor("#F472B6"))
            return
        self._pill(self.wake_pill, "호출어 ON" if enabled else "호출어 OFF", QColor("#34D399"), enabled)

    def set_voice_pill(self, voice: str) -> None:
        key = resolve_tts_voice(voice)
        self._pill(self.voice_pill, f"음성: {TTS_VOICE_LABELS[key]}", QColor("#C084FC"))

    # ------------------------------------------------------------------ input / status

    def _submit_text(self) -> None:
        text = self.input_box.text().strip()
        if text:
            self.command_submitted.emit(text)

    def _trigger_sample(self, text: str) -> None:
        self.input_box.setText(text)
        self.command_submitted.emit(text)

    def set_audio_level(self, level: float) -> None:
        self.spectrum.set_level(level)

    def set_status(self, text: str, is_listening: bool = False) -> None:
        self.status_label.setText(text)
        self.mic_btn.setText("중지" if is_listening else "음성")
        if is_listening:
            self.mic_btn.setStyleSheet(
                "background-color: rgba(34, 211, 238, 40); border: 1px solid #22d3ee; "
                "color: #ecfeff; border-radius: 11px;"
            )
        else:
            self.mic_btn.setStyleSheet("")
            self.spectrum.set_level(0.0)

    # ------------------------------------------------------------------ cards

    def _clear_results(self) -> None:
        self._action_buttons = {}
        while self.result_layout.count():
            item = self.result_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _show_empty(self) -> None:
        self._clear_results()
        lbl = QLabel("말씀하신 내용을 분석해 요약과 실행 카드를 보여드립니다.\n'유튜브 켜줘', '오늘 지출 얼마야?'처럼 말해 보세요.")
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: #64748b; font-size: 12px; padding: 12px 2px; line-height: 150%;")
        self.result_layout.addWidget(lbl)

    @staticmethod
    def _style_done(btn: QPushButton, ok: bool = True) -> None:
        btn.setEnabled(False)
        if ok:
            btn.setText("완료")
            btn.setStyleSheet(
                "background: rgba(16,185,129,32); border: 1px solid rgba(52,211,153,130); "
                "color: #6ee7b7; border-radius: 10px; font-weight: 700;"
            )
        else:
            btn.setText("실패")
            btn.setStyleSheet(
                "background: rgba(244,63,94,28); border: 1px solid rgba(251,113,133,130); "
                "color: #fda4af; border-radius: 10px; font-weight: 700;"
            )

    def mark_action_result(self, action_id: str, ok: bool) -> None:
        btn = self._action_buttons.get(action_id)
        if btn is not None:
            self._style_done(btn, ok)

    def show_judgment(self, result: dict[str, Any], executed_ids: set[str] | None = None) -> None:
        self._clear_results()
        executed_ids = executed_ids or set()
        accent, _ = theme_colors("analyzing" if result.get("actions") else "standby")

        intent_lbl = result.get("intentLabel", result.get("intent", ""))
        urgency_lbl = result.get("urgencyLabel", result.get("urgency", ""))
        conf_pct = int(round(float(result.get("confidence", 0.85)) * 100))

        # User utterance capsule (right aligned, like a chat bubble)
        transcript = (result.get("transcript") or "").strip()
        if transcript:
            row = QHBoxLayout()
            row.addStretch()
            bubble = QLabel(transcript)
            bubble.setWordWrap(len(transcript) > 22)  # short commands stay on one line
            bubble.setMaximumWidth(290)
            bubble.setStyleSheet(
                "color: #e0f2fe; background: rgba(56, 189, 248, 30); border: 1px solid rgba(56, 189, 248, 70); "
                "border-radius: 14px; padding: 7px 12px; font-size: 12px;"
            )
            row.addWidget(bubble)
            holder = QWidget()
            holder.setStyleSheet("background: transparent;")
            holder.setLayout(row)
            row.setContentsMargins(0, 0, 0, 0)
            self.result_layout.addWidget(holder)

        # AI response card
        summary_card = QFrame()
        summary_card.setStyleSheet(
            "QFrame { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 rgba(255,255,255,12), "
            "stop:1 rgba(255,255,255,5)); border: 1px solid rgba(148, 163, 184, 36); border-radius: 15px; }"
        )
        sc_layout = QVBoxLayout(summary_card)
        sc_layout.setContentsMargins(14, 12, 14, 13)
        sc_layout.setSpacing(7)

        meta_row = QHBoxLayout()
        pill = QLabel(f"{intent_lbl} · {urgency_lbl}")
        pill.setStyleSheet(
            f"color: {accent.name()}; background: rgba({accent.red()},{accent.green()},{accent.blue()},26); "
            "border: none; border-radius: 8px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
        )
        meta_row.addWidget(pill)
        meta_row.addStretch()
        conf = QLabel(f"신뢰도 {conf_pct}%")
        conf.setStyleSheet("color: #64748b; font-size: 11px; border: none; background: transparent;")
        meta_row.addWidget(conf)
        sc_layout.addLayout(meta_row)

        reply = QLabel(result.get("reply_text", ""))
        reply.setWordWrap(True)
        reply.setStyleSheet(
            "color: #f1f5f9; font-size: 13px; font-weight: 600; border: none; background: transparent; "
            "line-height: 155%;"
        )
        sc_layout.addWidget(reply)

        summary = QLabel(result.get("summary", ""))
        summary.setWordWrap(True)
        summary.setStyleSheet("color: #94a3b8; font-size: 11px; border: none; background: transparent;")
        sc_layout.addWidget(summary)
        self.result_layout.addWidget(summary_card)

        for action in result.get("actions", []):
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background: rgba(255, 255, 255, 5); border: 1px solid rgba(148, 163, 184, 28); "
                "border-radius: 13px; } QFrame:hover { border: 1px solid rgba(56, 189, 248, 110); }"
            )
            card_layout = QHBoxLayout(card)
            card_layout.setContentsMargins(12, 10, 12, 10)
            card_layout.setSpacing(10)

            info = QVBoxLayout()
            info.setSpacing(2)
            p_lbl = QLabel(action.get("plugin", "ACTION"))
            p_lbl.setStyleSheet("color: #7dd3fc; font-size: 10px; font-weight: 700; border: none; background: transparent;")
            t_lbl = QLabel(action.get("title", "작업"))
            t_lbl.setWordWrap(True)
            t_lbl.setStyleSheet("color: #f8fafc; font-size: 12px; font-weight: 600; border: none; background: transparent;")
            d_lbl = QLabel(action.get("detail", ""))
            d_lbl.setWordWrap(True)
            d_lbl.setStyleSheet("color: #64748b; font-size: 11px; border: none; background: transparent;")
            info.addWidget(p_lbl)
            info.addWidget(t_lbl)
            info.addWidget(d_lbl)
            card_layout.addLayout(info, 1)

            run_btn = QPushButton("실행")
            run_btn.setObjectName("accentBtn")
            run_btn.setFixedSize(58, 30)
            action_id = str(action.get("id") or id(action))
            self._action_buttons[action_id] = run_btn
            if action_id in executed_ids:
                self._style_done(run_btn)  # already executed automatically
            else:

                def _on_click(_=False, act=action, btn=run_btn):
                    self._style_done(btn)
                    self.action_triggered.emit(act)

                run_btn.clicked.connect(_on_click)
            card_layout.addWidget(run_btn)
            self.result_layout.addWidget(card)

        self.result_layout.addStretch()
        self.adjustSize()


class DynamicIslandBar(QWidget):
    """One-line caption at the top centre of the screen: what was heard, the reply, the result.

    Click-through and never focused, so it cannot get in the way of the app underneath.
    """

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.label = QLabel(self)  # a child: Qt skips stylesheet backgrounds on translucent windows
        self.label.setTextFormat(Qt.PlainText)  # heard text and replies are never markup
        self.label.setAlignment(Qt.AlignCenter)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(ISLAND_FADE_MS)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.hide)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(ISLAND_VISIBLE_MS)
        self._timer.timeout.connect(self._fade.start)

    def apply_theme(self, theme: dict[str, Any]) -> None:
        css = theme_css(theme)
        self.label.setStyleSheet(
            f"QLabel {{ background: {css['bg_top']}; color: {css['text']}; "
            f"border: 1px solid {css['accent_line']}; border-radius: 20px; padding: 0 22px; "
            "font-family: 'Malgun Gothic', 'Segoe UI', sans-serif; font-size: 14px; font-weight: 600; }"
        )

    def show_text(self, text: str) -> None:
        line = " ".join((text or "").split())
        screen = QGuiApplication.primaryScreen()
        if not line or screen is None:
            return
        self._fade.stop()
        self.label.ensurePolished()  # font metrics must come from the stylesheet font
        metrics = self.label.fontMetrics()
        geo = screen.availableGeometry()
        room = min(ISLAND_MAX_WIDTH, geo.width() - 40) - 48
        line = metrics.elidedText(line, Qt.ElideRight, room)
        self.label.setText(line)
        self.setFixedSize(metrics.horizontalAdvance(line) + 48, 40)
        self.label.resize(self.size())
        self.move(geo.center().x() - self.width() // 2, geo.top() + 10)
        self.setWindowOpacity(1.0)
        self.show()
        self._timer.start()


class JarvisOverlayApp(QWidget):
    """Sleek floating translucent luminous fluid orb over the Windows desktop."""

    ORB_SIZE = 132

    def __init__(self):
        super().__init__()
        self.storage = LocalStorage(DATA_ROOT)
        self.config = load_config(self.storage)
        self.signals = WorkerSignals()

        self.mode = "standby"  # standby | listening | analyzing | wake (background capture)
        self._speaking = False  # TTS playing (drives the "speaking" theme)
        self.t = 0.0
        self.halo_angle = 0.0
        self.ring_angle = 0.0  # outer tick ring, slow clockwise
        self.arc_angle = 0.0  # middle neon arcs, counter-clockwise
        self._visual_state = "standby"
        self.audio_level = 0.0
        self.target_audio_level = 0.0
        self._hovered = False

        self._dragging = False
        self._drag_moved = False
        self._drag_offset = QPoint()
        self._base_y = 0.0
        self._vel_x = 1.05
        self._vel_y = 0.72

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(self.ORB_SIZE, self.ORB_SIZE)
        self.setCursor(QCursor(Qt.OpenHandCursor))
        try:
            self.hud = load_hud_config(self.storage.get_hud_profile())
        except Exception:  # unreadable DB: keep the default look for this session
            self.hud = default_hud_config()
        self.drawer = SleekGlassDrawer(expense_provider=lambda: self.storage.summarize_expenses("today"))
        self.island = DynamicIslandBar()
        self._apply_hud()
        self.drawer.command_submitted.connect(self.run_judgment)
        self.drawer.mic_toggled.connect(self.toggle_listening)
        self.drawer.action_triggered.connect(self.execute_action)
        self.drawer.settings_requested.connect(self.open_settings)
        self.drawer.set_voice_pill(self.config.get("ttsVoice", DEFAULT_TTS_VOICE))

        self.signals.audio_level.connect(self._on_audio_level)
        self.signals.status_text.connect(self._on_status_text)
        self.signals.transcript_ready.connect(self._on_transcript_ready)
        self.signals.judgment_ready.connect(self._on_judgment_ready)
        self.signals.error_text.connect(self._on_error_text)
        self.signals.recording_done.connect(self._on_recording_done)
        self.signals.tts_started.connect(self._on_tts_started)
        self.signals.tts_finished.connect(self._on_tts_finished)
        self.signals.offline_wake.connect(self._on_offline_wake)
        self.signals.offline_error.connect(self._on_offline_error)
        self.signals.timer_fired.connect(self._on_timer_fired)
        self.signals.vision_ready.connect(self._on_vision_ready)
        for window in (self, self.drawer):  # Esc cuts the current reply short
            QShortcut(QKeySequence(Qt.Key_Escape), window, activated=self._interrupt_speech)

        # Desktop commands (app launch / search / timers / history queries)
        self.timers = TimerManager()

        self.recorder = self._build_recorder()

        # Wake word (Phase 2/3). Listen sources:
        #   "manual"  = orb click / menu (Phase 1 behaviour)
        #   "wake"    = transcript-engine standby loop (records + STT, re-armed continuously)
        #   "command" = one follow-up command capture after an offline (openWakeWord) detection
        #   "confirm" = the spoken yes/no answer to a PC command that needs approval
        self._offline_disabled = False  # set when the offline engine failed at runtime
        self.wake_sm = self._build_wake_machine()
        self.drawer.set_wake_pill(self._wake_enabled())
        self.offline_listener: OfflineWakeListener | None = None
        self._listen_source = "manual"
        self._pending_manual_listen = False
        self._wake_capture_started = time.monotonic()
        self._wake_error_streak = 0
        self._wake_resume_at = 0.0

        self._place_initial_position()
        self._setup_tray()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick_animation)
        self.timer.start(16)

        self.wake_timer = QTimer(self)
        self.wake_timer.timeout.connect(self._check_wake_timeout)
        self.wake_timer.start(WAKE_TIMEOUT_POLL_MS)
        app = QApplication.instance()
        app.aboutToQuit.connect(self._stop_offline_listener)
        app.aboutToQuit.connect(self.timers.cancel_all)

        # Global hotkeys (Windows only; silently skipped elsewhere)
        self.hotkeys = GlobalHotkeyManager(self._on_global_hotkey)
        failed = self.hotkeys.register_all()
        if self.hotkeys.enabled:
            app.installNativeEventFilter(self.hotkeys)
            app.aboutToQuit.connect(self.hotkeys.unregister_all)
        listen_key = self.hotkeys.labels[HOTKEY_LISTEN]
        self.setToolTip(
            "클릭: 음성 인식 · 더블클릭: 패널 열기/접기 · 드래그: 이동 · 우클릭: 메뉴\n"
            f"{listen_key}: 즉시 음성 인식 · Ctrl+Alt+W: 호출어 대기 켜기/끄기"
        )
        if listen_key != GLOBAL_HOTKEYS[0][3]:
            logger.info("음성 인식 단축키를 %s로 바꿔 등록했습니다.", listen_key)
            self.drawer.set_status(f"{GLOBAL_HOTKEYS[0][3]}를 다른 프로그램이 써서 {listen_key}로 음성 인식을 시작합니다.")
        if failed:
            logger.warning("글로벌 단축키 등록 실패(다른 프로그램이 사용 중): %s", ", ".join(failed))
            self.drawer.set_status(
                f"단축키 {', '.join(failed)}는 다른 프로그램이 사용 중이라 등록하지 못했습니다."
            )

        self._last_target_hwnd = 0
        # Wake word settings changed from the web UI land in SQLite; poll and apply them.
        self.settings_sync_timer = QTimer(self)
        self.settings_sync_timer.timeout.connect(self._sync_wake_settings_from_storage)
        self.settings_sync_timer.start(WAKE_SETTINGS_SYNC_MS)

        if self._wake_enabled():
            QTimer.singleShot(800, self._schedule_wake_listen)

    # ------------------------------------------------------------------
    # Wake word (Phase 2)
    # ------------------------------------------------------------------

    def _sync_wake_settings_from_storage(self) -> bool:
        """Apply wake settings saved by the web app. Returns True when something changed."""
        try:
            saved = self.storage.get_setting(WAKE_WORD_SETTING_KEY)
        except Exception:
            return False
        if not isinstance(saved, dict):
            return False
        settings, _ = normalize_wake_settings(saved)
        if settings is None:
            return False
        incoming = wake_settings_to_config(settings)
        if all(self.config.get(k) == v for k, v in incoming.items()):
            return False
        was_enabled = self._wake_enabled()
        self.config.update(incoming)
        self._rebuild_wake_machine()
        self._update_wake_tray_text()
        if self._wake_enabled() and not was_enabled:
            self.drawer.set_status(self._wake_idle_text())
            self._schedule_wake_listen()
        elif not self._wake_enabled() and was_enabled:
            self._stop_background_capture()
            self.drawer.set_status("호출어 대기를 껐습니다. (웹 설정에서 변경됨)")
        elif self._wake_enabled():
            self._schedule_wake_listen()
        return True

    def _build_wake_machine(self) -> WakeWordStateMachine:
        return build_overlay_wake_machine(self.config, force_transcript=self._offline_disabled)

    def _rebuild_wake_machine(self) -> None:
        """Apply new settings: fresh state machine, offline listener restarted if needed."""
        self._stop_offline_listener()
        call_mode = self.wake_sm.call_mode
        self.wake_sm = self._build_wake_machine()
        self.wake_sm.call_mode = call_mode  # a settings change must not hang up the call
        self._wake_error_streak = 0
        self._wake_resume_at = 0.0

    def _wake_enabled(self) -> bool:
        return bool(self.config.get("wakeWordEnabled", False))

    def _standby_active(self) -> bool:
        """The background listening loop runs for the wake word or for a continuous call."""
        return self._wake_enabled() or self.wake_sm.call_mode

    def _stop_background_capture(self) -> None:
        if not self._standby_active() and self.recorder.is_recording and self._listen_source in ("wake", "command"):
            self.recorder.stop()

    def _set_call_mode(self, enabled: bool) -> None:
        """Continuous call on/off. Never saved: a restart must not reopen the microphone."""
        self.wake_sm.call_mode = enabled
        self._update_wake_tray_text()
        if enabled:
            self._note_wake_success()  # start now even if the wake loop was backing off
            self._report(CALL_IDLE_TEXT)
        else:
            self._stop_background_capture()
            self._report("연속 통화를 종료했습니다.")
        self._schedule_wake_listen()

    def _toggle_call_mode(self) -> None:
        self._set_call_mode(not self.wake_sm.call_mode)

    def _call_menu_text(self) -> str:
        return "연속 통화 모드: 켜짐" if self.wake_sm.call_mode else "연속 통화 모드: 꺼짐"

    def _report(self, message: str) -> None:
        """Panel status plus the caption bar, for results worth seeing with the panel closed."""
        self.drawer.set_status(message)
        self.island.show_text(message)

    # --- persona ---------------------------------------------------------------

    def _persona(self) -> str:
        try:
            return resolve_persona(self.storage.get_setting(PERSONA_SETTING_KEY))
        except Exception:  # unreadable DB
            return DEFAULT_PERSONA

    def _set_persona(self, key: str) -> None:
        """Switch tone, voice and HUD theme together."""
        persona = PERSONAS[key]
        self.storage.set_setting(PERSONA_SETTING_KEY, key)
        self.config["ttsVoice"] = persona["voice"]
        save_config(self.config, self.storage)
        self.hud = validate_hud_config({**self.hud, "theme": {"preset": persona["themePreset"]}})
        self.storage.save_hud_profile(self.hud)
        self._apply_hud()
        self.drawer.set_voice_pill(persona["voice"])
        self._report(f"페르소나: {persona['label']}")

    def _add_persona_menu(self, menu: QMenu) -> QMenu:
        sub = menu.addMenu("페르소나")
        group = QActionGroup(sub)
        for key, persona in PERSONAS.items():
            action = sub.addAction(persona["label"])
            action.setCheckable(True)
            action.setData(key)
            group.addAction(action)
            action.triggered.connect(lambda _=False, k=key: self._set_persona(k))

        def _sync() -> None:  # it may have been changed in settings or the web app
            current = self._persona()
            for action in group.actions():
                action.setChecked(action.data() == current)

        sub.aboutToShow.connect(_sync)
        return sub

    def _uses_offline_engine(self) -> bool:
        return getattr(self.wake_sm, "engine_name", "transcript") == "openwakeword"

    def _set_wake_enabled(self, enabled: bool) -> None:
        self.config["wakeWordEnabled"] = bool(enabled)
        save_config(self.config, self.storage)
        self._rebuild_wake_machine()
        self._update_wake_tray_text()
        if enabled:
            self.drawer.set_status(self._wake_idle_text())
            self._schedule_wake_listen()
        else:
            self._stop_background_capture()
            self.drawer.set_status("호출어 대기를 껐습니다. 오브를 클릭해 말씀하세요.")

    # --- offline (openWakeWord) listener -------------------------------------

    def _stop_offline_listener(self) -> None:
        if self.offline_listener is not None:
            self.offline_listener.stop()
            self.offline_listener = None

    def _pause_offline_listener(self) -> None:
        if self.offline_listener is not None:
            self.offline_listener.pause()

    def _ensure_offline_listener(self) -> None:
        if self.offline_listener is None:
            self.offline_listener = OfflineWakeListener(
                engine=self.wake_sm.engine,
                on_detected=self.signals.offline_wake.emit,
                on_error=self.signals.offline_error.emit,
                device_index=self.config.get("micDeviceIndex"),
            )
            self.offline_listener.start()
        else:
            self.offline_listener.resume()

    def _on_offline_wake(self, match: Any, _preroll: bytes) -> None:
        if not self._wake_enabled() or self.mode != "standby" or self.recorder.is_recording:
            return
        res = self.wake_sm.on_wake_detected(match)
        if res.get("action") != "prompt_command":
            return
        # Hand the microphone to the normal recorder for one follow-up command.
        self._pause_offline_listener()
        self._show_wake_prompt()
        self._listen_source = "command"
        self._wake_capture_started = time.monotonic()
        self.recorder = self._build_recorder()
        self.mode = "listening"
        self.recorder.start()

    def _on_offline_error(self, msg: str) -> None:
        logger.error("오프라인 호출어 엔진 오류, 전사 방식으로 전환: %s", msg)
        # The offline engine is optional: fall back to transcript matching instead of dying.
        self._offline_disabled = True
        self._rebuild_wake_machine()
        self.drawer.set_status(f"{msg} — 전사 방식 호출어로 전환합니다.")
        self._schedule_wake_listen(WAKE_ERROR_BACKOFF_BASE_MS)

    def _toggle_wake_word(self) -> None:
        self._set_wake_enabled(not self._wake_enabled())

    def _wake_idle_text(self) -> str:
        if self.wake_sm.call_mode:
            return CALL_IDLE_TEXT
        words = self.config.get("wakeWords") or default_wake_settings()["wakeWords"]
        return f"호출어 대기 중 — \"{words[0]}\"라고 불러 주세요"

    def _wake_menu_text(self) -> str:
        return "호출어 대기: 켜짐" if self._wake_enabled() else "호출어 대기: 꺼짐"

    def _update_wake_tray_text(self) -> None:
        action = getattr(self, "a_wake_tray", None)
        if action is not None:
            action.setText(self._wake_menu_text())
        action = getattr(self, "a_call_tray", None)
        if action is not None:
            action.setText(self._call_menu_text())
        self.drawer.set_wake_pill(self._wake_enabled(), self.wake_sm.call_mode)

    def _schedule_wake_listen(self, delay_ms: int = WAKE_RELISTEN_DELAY_MS) -> None:
        if self._standby_active():
            QTimer.singleShot(delay_ms, self._start_wake_listen)

    def _start_wake_listen(self) -> None:
        """(Re)arm wake word listening while idle (offline listener or STT standby loop)."""
        if not self._standby_active() or self.recorder.is_recording:
            return
        if self.mode != "standby" or self.wake_sm.state in (
            AssistantState.SPEAKING,
            AssistantState.AWAITING_CONFIRMATION,
        ):
            return
        remaining = self._wake_resume_at - time.monotonic()
        if remaining > 0:  # error backoff in effect
            QTimer.singleShot(int(remaining * 1000) + 10, self._start_wake_listen)
            return
        call_mode = self.wake_sm.call_mode
        if self._uses_offline_engine() and not call_mode:
            self._listen_source = "wake"
            self._ensure_offline_listener()
            return
        self._pause_offline_listener()  # during a call the recorder owns the microphone
        self._listen_source = "wake"
        self._wake_capture_started = time.monotonic()
        self.recorder = self._build_recorder()
        self.mode = "listening" if call_mode else "wake"  # a call visibly listens
        self.recorder.start()

    def _note_wake_success(self) -> None:
        self._wake_error_streak = 0
        self._wake_resume_at = 0.0

    def _wake_backoff_ms(self) -> int:
        """Register one hard failure and return the delay before the loop may re-arm."""
        self._wake_error_streak += 1
        delay = min(
            WAKE_ERROR_BACKOFF_BASE_MS * (2 ** (self._wake_error_streak - 1)),
            WAKE_ERROR_BACKOFF_MAX_MS,
        )
        self._wake_resume_at = time.monotonic() + delay / 1000.0
        return delay

    def _remember_external_window(self) -> None:
        """Track the last active non-overlay HWND so foreground PC commands land in the user's window."""
        hwnd = get_foreground_window()
        if not hwnd:
            return
        own = {int(self.winId()), int(self.drawer.winId())}
        if hwnd not in own:
            self._last_target_hwnd = hwnd

    def _check_wake_timeout(self) -> None:
        self._remember_external_window()
        if not self._standby_active():
            return
        if self.recorder.is_recording and self._listen_source in ("wake", "command", "confirm"):
            # A capture is in progress: STT latency must not eat the 4s command window.
            # The transcript is evaluated at the capture's start time instead.
            return
        if self.wake_sm.check_timeout():
            self.drawer.set_status(self._wake_idle_text())

    def _handle_wake_transcript(self, text: str) -> None:
        res = self.wake_sm.on_transcript(text, now=self._wake_capture_started)
        action = res.get("action")
        if action == "execute_command":
            command = res.get("command", "")
            self.drawer.input_box.setText(command)
            self.run_judgment(command)
        elif action == "prompt_command":
            self._show_wake_prompt()
        elif action == "call_ended":
            self._set_call_mode(False)
        # "ignored" -> stay quietly in standby; the loop re-arms on recording_done.

    def _show_wake_prompt(self) -> None:
        self.drawer.set_status(WAKE_PROMPT_TEXT)
        if not self.drawer.isVisible():
            self.drawer.show()
            self._dock_drawer()
        QApplication.beep()

    def _on_tts_started(self) -> None:
        self._speaking = True
        self._pause_offline_listener()
        self.wake_sm.on_tts_start()

    def _on_tts_finished(self) -> None:
        self._speaking = False
        if self.wake_sm.state == AssistantState.SPEAKING:
            self.wake_sm.on_tts_end()
        if self.wake_sm.state == AssistantState.AWAITING_CONFIRMATION:
            self._listen_for_confirmation()  # the question was just asked
            return
        self._schedule_wake_listen()

    # ------------------------------------------------------------------
    # PC control: spoken approval & barge-in
    # ------------------------------------------------------------------

    def _ask_confirmation(self, action: dict[str, Any], question: str) -> None:
        self.wake_sm.request_confirmation(action)
        self.drawer.set_status(question)
        if not self._speak(question):  # TTS off: listen for the answer right away
            self._listen_for_confirmation()

    def _listen_for_confirmation(self) -> None:
        if self.recorder.is_recording:
            return
        self._pause_offline_listener()
        self._listen_source = "confirm"
        self._wake_capture_started = time.monotonic()
        self.recorder = self._build_recorder()
        self.mode = "listening"
        self._report("'네' 또는 '취소'라고 말씀해 주세요…")
        self.drawer.set_status("'네' 또는 '취소'라고 말씀해 주세요…", is_listening=True)
        self.recorder.start()

    def _handle_confirmation(self, text: str) -> None:
        res = self.wake_sm.answer_confirmation(text, now=self._wake_capture_started)
        verdict = res.get("action")
        if verdict == "confirmed":
            self.wake_sm.finish_processing(has_tts=False)
            outcome = self.execute_action(res["pending"], speak=False)
            if not outcome.get("ok"):
                self._speak(outcome.get("message") or "실행하지 못했어요.")
        elif verdict == "cancelled":
            self.drawer.set_status("취소했어요.")
            self._speak("취소했어요.")
        elif self.wake_sm.state == AssistantState.AWAITING_CONFIRMATION:
            self.drawer.set_status(f"'{text}' — 잘 못 알아들었어요. '네' 또는 '취소'라고 말씀해 주세요.")
        # unclear answers re-listen from _on_recording_done until the 8s window closes

    def _grab_screen_jpeg(self) -> bytes | None:
        """The primary monitor as JPEG bytes (Qt only, no extra package)."""
        screen = QGuiApplication.primaryScreen()
        pix = screen.grabWindow(0) if screen is not None else None
        if pix is None or pix.isNull():
            return None
        if pix.width() > VISION_MAX_WIDTH:
            pix = pix.scaledToWidth(VISION_MAX_WIDTH, Qt.SmoothTransformation)
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        pix.save(buf, "JPG", 80)
        return bytes(buf.data())

    def _start_vision(self, action: dict[str, Any]) -> dict[str, Any]:
        """Grab the screen now, ask Gemini on a worker thread, answer in _on_vision_ready."""
        payload = action.get("payload") or {}
        api_key = (self.config.get("geminiApiKey") or "").strip()
        if self.island.isVisible():  # the caption repeats the request: keep it out of the picture
            self.island.hide()
            QThread.msleep(50)  # let the desktop repaint without it
        image = self._grab_screen_jpeg() if api_key else None
        if image is None:
            message = (
                "화면 인식은 설정에서 Gemini API 키를 넣어야 쓸 수 있어요."
                if not api_key else "화면을 캡처하지 못했어요."
            )
            self.signals.vision_ready.emit({"kind": "error", "text": message})
            return {"ok": False, "message": message}
        kind = "click" if action.get("type") == "vision_click" else "describe"
        self.mode = "analyzing"
        self.drawer.set_status("화면을 보는 중…")

        ollama_model = self.config.get("ollamaModel") or "gemma3"

        def _worker() -> None:
            try:
                if kind == "describe":
                    question = payload.get("question", "")
                    out = {"kind": kind, "text": describe_screen(image, api_key, question, ollama_model=ollama_model)}
                else:
                    target = payload.get("target", "")
                    out = {"kind": kind, "target": target, **locate_on_screen(image, api_key, target, ollama_model=ollama_model)}
            except Exception as exc:
                logger.warning("화면 인식 실패: %s", exc)
                out = {"kind": "error", "text": f"화면 인식에 실패했어요: {exc}"}
            self.signals.vision_ready.emit(out)

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "message": "화면을 보는 중…"}

    def _on_vision_ready(self, out: dict[str, Any]) -> None:
        self.mode = "standby"
        if out.get("kind") == "click":
            if not out.get("found"):
                message = f"화면에서 '{out.get('target')}'을 찾지 못했어요."
            else:
                label = out.get("label") or out.get("target") or "그곳"
                action = {
                    "id": f"act_vision_click_{int(time.time() * 1000)}",
                    "type": "pc_control",
                    "plugin": "화면 클릭",
                    "title": f"화면의 '{label}' 클릭",
                    "payload": {"command": "vision_click", "x": out["x"], "y": out["y"], "target": label},
                }
                self._ask_confirmation(action, f"화면의 '{label}'을 클릭할까요? 네 또는 취소라고 말씀해 주세요.")
                return
        else:
            message = out.get("text") or "화면에서 설명할 내용을 찾지 못했어요."
        self.drawer.set_status(message)
        if not self._speak(message):
            self._schedule_wake_listen()

    def _interrupt_speech(self) -> bool:
        """Orb click / Esc / listen hotkey while a reply plays: stop it. True if speech was cut."""
        if not self._speaking:
            return False
        if self.wake_sm.pending_action is not None:  # cutting the question off means "never mind"
            self.wake_sm.pending_action = None
            self.drawer.set_status("취소했어요.")
        stop_speaking()
        return True

    def _build_recorder(self) -> NativeVoiceRecorder:
        return NativeVoiceRecorder(
            on_level=self.signals.audio_level.emit,
            on_transcript=self.signals.transcript_ready.emit,
            on_status=self.signals.status_text.emit,
            on_error=self.signals.error_text.emit,
            on_done=self.signals.recording_done.emit,
            device_index=self.config.get("micDeviceIndex"),
            groq_api_key=self.config.get("groqApiKey", ""),
        )

    def _place_initial_position(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            x = geo.right() - self.ORB_SIZE - 36
            y = geo.bottom() - self.ORB_SIZE - 48
            self.move(x, y)
            self._base_y = float(y)

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        pix = QPixmap(32, 32)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        grad = QRadialGradient(16, 16, 14)
        grad.setColorAt(0.0, QColor("#7dd3fc"))
        grad.setColorAt(0.6, QColor("#0284c7"))
        grad.setColorAt(1.0, QColor("#0f172a"))
        p.setBrush(grad)
        p.setPen(Qt.NoPen)
        p.drawEllipse(3, 3, 26, 26)
        p.end()

        self.tray = QSystemTrayIcon(QIcon(pix), self)
        self.tray.setToolTip("YS AI 음성 비서")
        menu = QMenu()
        a_hud = QAction("패널 열기 / 접기", self)
        a_hud.triggered.connect(self.toggle_drawer)
        a_mic = QAction("음성 인식 시작", self)
        a_mic.triggered.connect(self.toggle_listening)
        a_cfg = QAction("설정 (마이크 / 엔진)", self)
        a_cfg.triggered.connect(self.open_settings)
        self.a_wake_tray = QAction(self._wake_menu_text(), self)
        self.a_wake_tray.triggered.connect(self._toggle_wake_word)
        self.a_call_tray = QAction(self._call_menu_text(), self)
        self.a_call_tray.triggered.connect(self._toggle_call_mode)
        self.a_startup_tray = QAction(self._startup_menu_text(), self)
        self.a_startup_tray.setEnabled(startup_supported())
        self.a_startup_tray.triggered.connect(self._toggle_startup)
        self.a_admin_tray = QAction(self._admin_startup_menu_text(), self)
        self.a_admin_tray.setEnabled(startup_supported())
        self.a_admin_tray.triggered.connect(self._toggle_admin_startup)
        a_logs = QAction("로그 폴더 열기", self)
        a_logs.triggered.connect(self._open_log_folder)
        a_quit = QAction("종료", self)
        a_quit.triggered.connect(QApplication.instance().quit)
        menu.addAction(a_hud)
        menu.addAction(a_mic)
        menu.addAction(self.a_wake_tray)
        menu.addAction(self.a_call_tray)
        self._add_persona_menu(menu)
        menu.addAction(self.a_startup_tray)
        menu.addAction(self.a_admin_tray)
        menu.addAction(a_cfg)
        menu.addAction(a_logs)
        menu.addSeparator()
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.show()

    def _dock_drawer(self) -> None:
        if not self.drawer.isVisible():
            return
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else QRectF(0, 0, 1920, 1080).toRect()
        dw, dh = self.drawer.width(), self.drawer.height()

        if self.x() - dw - 6 >= geo.left():
            dx = self.x() - dw - 6
        else:
            dx = min(geo.right() - dw, self.x() + self.ORB_SIZE + 6)
        dy = max(geo.top() + 8, min(geo.bottom() - dh - 8, self.y() + (self.ORB_SIZE - dh) // 2))
        self.drawer.move(dx, dy)

    def toggle_drawer(self) -> None:
        if self.drawer.isVisible():
            self.drawer.hide()
        else:
            self.drawer.show()
            self._dock_drawer()
            self.drawer.raise_()

    def toggle_listening(self) -> None:
        self._remember_external_window()
        if self.recorder.is_recording:
            if self._listen_source == "wake":
                # Orb click during background standby -> switch to an explicit manual capture.
                self._pending_manual_listen = True
            self.recorder.stop()
            return
        self._pause_offline_listener()  # the manual recorder owns the microphone now
        self._listen_source = "manual"
        self.recorder = self._build_recorder()
        self.mode = "listening"
        if not self.drawer.isVisible():
            self.drawer.show()
            self._dock_drawer()
        self.drawer.set_status("듣고 있습니다… 말씀이 끝나면 자동으로 인식합니다", is_listening=True)
        self.recorder.start()

    def run_judgment(self, transcript: str) -> None:
        cleaned = (transcript or "").strip()
        if not cleaned:
            return
        self.mode = "analyzing"
        self.island.show_text(f"“{cleaned}”")
        self.drawer.set_status("말씀하신 내용을 판단하는 중…", is_listening=False)

        def _worker() -> None:
            try:
                try:
                    context = self.storage.get_recent_context(limit=4)
                except Exception:
                    context = None  # history unreadable: judge single-turn
                res = judge_utterance(
                    cleaned,
                    engine=self.config.get("engine", "local"),
                    gemini_api_key=self.config.get("geminiApiKey", ""),
                    ollama_model=self.config.get("ollamaModel", "gemma3"),
                    context=context,
                    persona=self._persona(),
                )
                self.storage.save_judgment(res)
                self.signals.judgment_ready.emit(res)
            except Exception as exc:
                logger.exception("판단 실행 오류")
                self.signals.error_text.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Global hotkeys & timers
    # ------------------------------------------------------------------

    def _on_global_hotkey(self, hotkey_id: int) -> None:
        if hotkey_id == HOTKEY_LISTEN:
            if self._interrupt_speech():
                return
            if not self.drawer.isVisible():
                self.drawer.show()
                self._dock_drawer()
            self.toggle_listening()
        elif hotkey_id == HOTKEY_WAKE:
            self._toggle_wake_word()

    def _on_timer_fired(self, info: dict[str, Any]) -> None:
        message = timer_done_message(info)
        self.drawer.set_status(message)
        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.showMessage("YS AI 타이머", message, QSystemTrayIcon.Information, 8000)
        QApplication.beep()
        self._speak_result(message)

    def _speak(self, text: str) -> bool:
        """Speak through the echo-guarded TTS path with the chosen voice. False if TTS is off.

        The caption bar shows the text either way.
        """
        self.island.show_text(text)
        if not (self.config.get("ttsEnabled", True) and (text or "").strip()):
            return False
        speak_text_async(
            text,
            voice=resolve_tts_voice(self.config.get("ttsVoice")),
            on_start=self.signals.tts_started.emit,
            on_end=self.signals.tts_finished.emit,
            qwen3_url=self.config.get("qwen3TtsUrl") or DEFAULT_QWEN3_TTS_URL,
        )
        return True

    def _speak_result(self, message: str) -> None:
        """Read out query answers, timer alerts etc. through the same TTS path."""
        self._speak(message)

    def execute_action(self, action: dict[str, Any], speak: bool = True) -> dict[str, Any]:
        """Run one action. ``speak=False`` lets the caller decide what to read out."""
        action_type = action.get("type")
        payload = action.get("payload") or {}
        if action_type in VISION_ACTION_TYPES:
            return self._start_vision(action)
        if action_type == "pc_control":
            # Confirm-tier commands reach here only after a spoken "예" or a click on the card.
            result = run_pc_command(
                payload.get("command", ""),
                payload,
                target_hwnd=self._last_target_hwnd,
            )
            message = result.get("message", "")
            self._report(message if result.get("ok") else f"실행 실패: {message}")
            return result
        if action_type in DESKTOP_ACTION_TYPES:
            try:
                result = execute_desktop_action(
                    action,
                    storage=self.storage,
                    timers=self.timers,
                    on_timer_fire=self.signals.timer_fired.emit,
                    open_url=webbrowser.open,
                )
            except Exception as exc:
                logger.exception("데스크톱 액션 실행 오류 (type=%s)", action_type)
                result = {"ok": False, "message": f"실행 오류: {exc}"}
            message = result.get("message", "")
            self._report(message if result.get("ok") else f"실행 실패: {message}")
            if speak and result.get("ok") and action_type == "query_history":
                self._speak_result(message)
            return result
        result: dict[str, Any] = {"ok": True, "message": ""}
        try:
            if action_type == "doc_create":
                saved = self.storage.save_markdown_note(
                    payload.get("title") or action.get("title") or "음성 메모",
                    payload.get("content") or "",
                    payload.get("createdAt"),
                )
                self._report(f"마크다운 파일 저장 완료: {saved.name}")
            elif action_type == "sheet_append":
                saved = self.storage.append_expense_csv(
                    payload.get("date") or "",
                    payload.get("category") or "일반",
                    payload.get("amount") or 0,
                    payload.get("memo") or "",
                )
                self._report(f"CSV 시트 기록 완료: {saved.name}")
            elif action_type == "calendar_create":
                saved = self.storage.save_ics_event(
                    payload.get("title") or action.get("title") or "새 일정",
                    payload.get("datetime"),
                    payload.get("description") or "",
                )
                open_google_calendar(payload, action.get("title", ""))
                self._report(f".ics 저장 및 캘린더 열기 완료: {saved.name}")
            elif action_type == "email_draft":
                open_gmail_draft(payload, action.get("title", ""))
                self._report("Gmail 초안 창을 열었습니다.")
        except Exception as exc:
            logger.exception("액션 실행 오류 (type=%s)", action_type)
            self._report(f"실행 오류: {exc}")
            result = {"ok": False, "message": f"실행 오류: {exc}"}
        return result

    def _apply_hud(self) -> None:
        self.drawer.apply_theme(self.hud["theme"])
        self.drawer.set_widgets(self.hud["widgets"])
        self.island.apply_theme(self.hud["theme"])

    def open_settings(self) -> None:
        persona, call_mode = self._persona(), self.wake_sm.call_mode
        dlg = SettingsDialog(self.config, self, hud=self.hud, persona=persona, call_mode=call_mode)
        if dlg.exec() == QDialog.Accepted:
            if dlg.persona_combo.currentData() != persona:
                self.storage.set_setting(PERSONA_SETTING_KEY, dlg.persona_combo.currentData())
            self.config.update(dlg.get_values())
            save_config(self.config, self.storage)
            self.hud = validate_hud_config(dlg.get_hud_values())
            self.storage.save_hud_profile(self.hud)  # same SQLite profile as GET/POST /api/hud/config
            self._apply_hud()
            self._offline_disabled = False  # let a newly chosen/installed engine be retried
            self._rebuild_wake_machine()
            self._update_wake_tray_text()
            self.drawer.set_voice_pill(self.config.get("ttsVoice", DEFAULT_TTS_VOICE))
            self._stop_background_capture()
            if dlg.call_check.isChecked() != call_mode:  # else keep a "대화 끝" said meanwhile
                self._set_call_mode(dlg.call_check.isChecked())
            self.drawer.set_status("설정을 저장했습니다. 바로 음성 인식을 테스트해 보세요.")
            self._schedule_wake_listen()

    def _on_audio_level(self, level: float) -> None:
        self.target_audio_level = level
        self.drawer.set_audio_level(level)

    def _on_status_text(self, text: str) -> None:
        if self._listen_source == "wake":
            # Background standby capture: keep the wake prompt / idle hint visible.
            return
        self.drawer.set_status(text, is_listening=self.recorder.is_recording)

    def _on_transcript_ready(self, text: str) -> None:
        self._note_wake_success()
        if self._listen_source == "confirm":
            self._handle_confirmation(text)
            return
        if self._listen_source == "manual":  # an explicit orb click runs whatever was said
            if self.wake_sm.call_mode and is_call_end_phrase(text):
                self._set_call_mode(False)
                return
            self.drawer.input_box.setText(text)
            self.run_judgment(text)
            return
        if self._standby_active():  # else: switched off mid-sentence, drop what was overheard
            self._handle_wake_transcript(text)

    def _on_judgment_ready(self, result: dict[str, Any]) -> None:
        self.mode = "standby"
        self._note_wake_success()
        self.wake_sm.finish_processing(has_tts=False)

        vision = next(
            (a for a in result.get("actions") or [] if isinstance(a, dict) and a.get("type") in VISION_ACTION_TYPES),
            None,
        )
        if vision is not None:  # the answer is spoken from _on_vision_ready
            self.drawer.show_judgment(result, {str(vision.get("id") or id(vision))})
            self._dock_drawer()
            self.execute_action(vision, speak=False)
            return

        # Safe commands (site open / web search / history query) run right away.
        auto_actions = auto_executable_actions(result, bool(self.config.get("autoExecuteSafeCommands", True)))
        executed_ids = {str(a.get("id") or id(a)) for a in auto_actions}
        self.drawer.show_judgment(result, executed_ids)
        self.drawer.set_status("판단이 완료되었습니다")
        self._dock_drawer()

        spoken = (result.get("reply_text") or "").strip()
        for action in auto_actions:
            outcome = self.execute_action(action, speak=False)
            self.drawer.mark_action_result(str(action.get("id") or id(action)), bool(outcome.get("ok")))
            if not outcome.get("ok"):
                spoken = outcome.get("message") or spoken
            elif action.get("type") == "query_history" and outcome.get("message"):
                spoken = outcome["message"]  # read the answer instead of "찾아볼게요"
        pending = confirm_pc_action(result)
        if pending is not None:  # close window / lock / typing: ask first, run on a spoken "예"
            self._ask_confirmation(pending, spoken)
            return
        if not self._speak(spoken):
            self._schedule_wake_listen()

    def _on_error_text(self, msg: str) -> None:
        was_analyzing = self.mode == "analyzing"
        source = self._listen_source
        self.mode = "standby"

        # Never leave the machine stuck in PROCESSING / LISTENING_COMMAND after a failure.
        if self.wake_sm.state in (
            AssistantState.PROCESSING,
            AssistantState.LISTENING_COMMAND,
            AssistantState.WAKE_DETECTED,
        ):
            self.wake_sm.reset()

        hard = was_analyzing or msg.startswith(HARD_RECORDER_ERROR_PREFIXES)
        if hard:
            logger.error("오류(source=%s): %s", source, msg)
        elif source != "wake":  # the silent standby loop's "no speech" is routine: don't spam
            logger.info("인식 실패(source=%s): %s", source, msg)
        # "No speech" style errors from the silent background loop are expected: stay quiet.
        if not (self._standby_active() and source == "wake" and not hard):
            self.drawer.set_status(msg, is_listening=False)

        if not self._standby_active():
            return
        if hard:
            # Judgment failures and mic/device failures: re-arm with exponential backoff so a
            # broken microphone cannot make the loop spin.
            delay = self._wake_backoff_ms()
            self.drawer.set_status(f"{msg} — {delay / 1000:.1f}초 후 듣기를 다시 시작합니다.")
            self._schedule_wake_listen(delay)
        else:
            self._schedule_wake_listen()

    def _on_recording_done(self) -> None:
        if self.mode in ("listening", "wake"):
            self.mode = "standby"
        self.drawer.set_status(self.drawer.status_label.text(), is_listening=False)
        if self._pending_manual_listen:
            self._pending_manual_listen = False
            self.toggle_listening()
            return
        if self._listen_source == "confirm" and self.wake_sm.state == AssistantState.AWAITING_CONFIRMATION:
            if self.wake_sm.check_timeout():
                self.drawer.set_status("대답이 없어서 취소했어요.")
            else:
                self._listen_for_confirmation()  # silence or an unclear answer: ask again
                return
        self._schedule_wake_listen()

    def _tick_animation(self) -> None:
        state = visual_state(self.mode, self._speaking)
        if state != self._visual_state:
            self._visual_state = state
            self.drawer.set_visual_state(state)
        speed = {"listening": 2.4, "analyzing": 3.0, "speaking": 1.6}.get(state, 1.0)
        self.t += 0.045 * speed
        self.halo_angle = (self.halo_angle + 0.9 * speed) % 360.0
        self.ring_angle = (self.ring_angle + 0.35 * speed) % 360.0
        arc_speed = 4.2 if state == "analyzing" else 1.3 * speed  # arcs accelerate while analyzing
        self.arc_angle = (self.arc_angle - arc_speed) % 360.0
        if self.mode != "listening":
            self.target_audio_level = 0.0
        self.audio_level += (self.target_audio_level - self.audio_level) * 0.22

        if not self._dragging and not self.drawer.isVisible():
            if self.config.get("freeRoam", False):
                screen = QGuiApplication.primaryScreen()
                if screen:
                    geo = screen.availableGeometry()
                    nx = self.x() + self._vel_x
                    ny = self.y() + self._vel_y
                    if nx <= geo.left() + 8 or nx + self.ORB_SIZE >= geo.right() - 8:
                        self._vel_x = -self._vel_x
                    if ny <= geo.top() + 8 or ny + self.ORB_SIZE >= geo.bottom() - 8:
                        self._vel_y = -self._vel_y
                    self.move(int(nx), int(ny))
                    self._base_y = float(self.y())
            else:
                bob = math.sin(self.t * 0.65) * 3.5
                self.move(self.x(), int(self._base_y + bob))

        self.update()

    def enterEvent(self, _event) -> None:
        self._hovered = True

    def leaveEvent(self, _event) -> None:
        self._hovered = False

    def paintEvent(self, _event) -> None:
        """3-layer telemetry orb: outer tick ring (cw), neon arc ring (ccw), glass core + ripples."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        state = self._visual_state
        c1, c2 = theme_colors(state)
        if state == "listening":
            energy = max(0.15, self.audio_level)
        elif state == "analyzing":
            energy = 0.45
        elif state == "speaking":
            energy = 0.3 + 0.25 * abs(math.sin(self.t * 1.8))  # breathing pulse
        else:
            energy = 0.08
        hover = 1.5 if self._hovered else 0.0
        core_r = 34.0 + hover + energy * 4.0

        def rgba(c: QColor, a: float) -> QColor:
            return QColor(c.red(), c.green(), c.blue(), int(max(0, min(255, a))))

        # Ambient aura
        aura_r = core_r + 30.0
        aura = QRadialGradient(cx, cy, aura_r)
        aura.setColorAt(0.0, rgba(c1, 70 + energy * 80))
        aura.setColorAt(0.55, rgba(c1, 20 + energy * 34))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(aura)
        painter.drawEllipse(QRectF(cx - aura_r, cy - aura_r, aura_r * 2, aura_r * 2))

        if self.hud.get("avatarMode") == "3d_holo":
            paint_holo_avatar(painter, cx, cy, core_r, self.t, energy, c1, c2)
            return

        # Layer 1: outer tick ring (36 ticks, slow clockwise; every 9th tick is a major mark)
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.ring_angle)
        outer_r = 61.0
        for i in range(36):
            major = i % 9 == 0
            length = 6.0 if major else 3.2
            alpha = (200 if major else 95) * (0.75 + 0.25 * math.sin(self.t * 1.3 + i * 0.5))
            tick_pen = QPen(rgba(c2, alpha), 1.6 if major else 1.0)
            tick_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(tick_pen)
            painter.drawLine(QPointF(0, -outer_r), QPointF(0, -outer_r + length))
            painter.rotate(10.0)
        painter.restore()

        # Layer 2: asymmetric neon arcs (counter-clockwise, faster while analyzing)
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.arc_angle)
        arc_r = 50.0 + energy * 2.0
        arc_rect = QRectF(-arc_r, -arc_r, arc_r * 2, arc_r * 2)
        for start, span, width, col, alpha in (
            (15, 118, 2.4, c1, 235),
            (200, 64, 1.8, c2, 200),
            (300, 22, 1.4, c2, 140),
        ):
            arc_pen = QPen(rgba(col, alpha), width)
            arc_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(arc_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawArc(arc_rect, int(start * 16), int(span * 16))
        # soft glow under the main arc
        glow_pen = QPen(rgba(c1, 55), 6.0)
        glow_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(glow_pen)
        painter.drawArc(arc_rect, 15 * 16, 118 * 16)
        painter.restore()

        # Layer 3: layered glass core
        core_rect = QRectF(cx - core_r, cy - core_r, core_r * 2, core_r * 2)
        clip = QPainterPath()
        clip.addEllipse(core_rect)
        base = QRadialGradient(cx - core_r * 0.3, cy - core_r * 0.35, core_r * 1.5)
        base.setColorAt(0.0, QColor(30, 44, 70, 248))
        base.setColorAt(0.5, QColor(12, 19, 34, 250))
        base.setColorAt(1.0, QColor(6, 10, 20, 252))
        painter.setPen(Qt.NoPen)
        painter.setBrush(base)
        painter.drawPath(clip)

        painter.save()
        painter.setClipPath(clip)
        # inner energy glow
        inner = QRadialGradient(cx, cy + core_r * 0.15, core_r * 1.05)
        inner.setColorAt(0.0, rgba(c1, 120 + energy * 100))
        inner.setColorAt(0.45, rgba(c2, 40 + energy * 50))
        inner.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(inner)
        painter.drawEllipse(core_rect)
        # audio-reactive ripples expanding from the centre
        painter.setBrush(Qt.NoBrush)
        for k in range(3):
            phase = (self.t * (0.55 + energy) + k / 3.0) % 1.0
            rr = 6.0 + phase * core_r * (0.9 + energy * 0.3)
            painter.setPen(QPen(rgba(c2, (1.0 - phase) * (90 + energy * 140)), 1.3))
            painter.drawEllipse(QRectF(cx - rr, cy - rr, rr * 2, rr * 2))
        # specular highlight
        spec = QRadialGradient(cx - core_r * 0.38, cy - core_r * 0.45, core_r * 0.7)
        spec.setColorAt(0.0, QColor(255, 255, 255, 70))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(spec)
        painter.drawEllipse(core_rect)
        painter.restore()

        # Glass rim
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(rgba(c2, 120 if self._hovered else 80), 1.2))
        painter.drawEllipse(core_rect)

        # Centre glyph: 5 bars that follow the voice / state
        for idx, ox in enumerate((-10, -5, 0, 5, 10)):
            center_weight = 1.0 - abs(idx - 2) * 0.25
            if state == "listening":
                bh = 5.0 + (5.0 + 16.0 * max(0.25, self.audio_level)) * center_weight * (
                    0.6 + 0.4 * abs(math.sin(self.t * 2.6 + idx * 0.9))
                )
            elif state == "analyzing":
                bh = 5.0 + 11.0 * abs(math.sin(self.t * 2.2 + idx * 0.7))
            elif state == "speaking":
                bh = 5.0 + 10.0 * center_weight * abs(math.sin(self.t * 3.0 + idx * 0.8))
            else:
                bh = 5.0 + 5.0 * center_weight + math.sin(self.t + idx * 0.6) * 1.6
            bar_pen = QPen(QColor(248, 250, 252, 235), 2.4)
            bar_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(bar_pen)
            painter.drawLine(QPointF(cx + ox, cy - bh / 2), QPointF(cx + ox, cy + bh / 2))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._drag_moved = False
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self.setCursor(QCursor(Qt.ClosedHandCursor))
        elif event.button() == Qt.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.LeftButton):
            new_pos = event.globalPosition().toPoint() - self._drag_offset
            if (new_pos - self.pos()).manhattanLength() > 4:
                self._drag_moved = True
            self.move(new_pos)
            self._base_y = float(new_pos.y())
            self._dock_drawer()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = False
            self.setCursor(QCursor(Qt.OpenHandCursor))
            if not self._drag_moved and not self._interrupt_speech():
                self.toggle_listening()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.toggle_drawer()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background: #10141d; color: #f1f5f9; border: 1px solid rgba(255,255,255,24); "
            "border-radius: 10px; padding: 6px; }"
            "QMenu::item { padding: 7px 16px; border-radius: 6px; }"
            "QMenu::item:selected { background: rgba(56, 189, 248, 45); }"
        )

        a_mic = menu.addAction("음성 듣기 중지" if self.recorder.is_recording else "음성 명령 듣기")
        a_mic.triggered.connect(self.toggle_listening)

        a_hud = menu.addAction("패널 접기" if self.drawer.isVisible() else "패널 열기")
        a_hud.triggered.connect(self.toggle_drawer)

        a_roam = menu.addAction(
            "화면 자유 이동: 켜짐" if self.config.get("freeRoam") else "화면 자유 이동: 꺼짐"
        )
        a_roam.triggered.connect(self._toggle_roam)

        a_tts = menu.addAction(
            "음성 답변: 켜짐" if self.config.get("ttsEnabled", True) else "음성 답변: 꺼짐"
        )
        a_tts.triggered.connect(self._toggle_tts)

        a_wake = menu.addAction(self._wake_menu_text())
        a_wake.triggered.connect(self._toggle_wake_word)

        a_call = menu.addAction(self._call_menu_text())
        a_call.triggered.connect(self._toggle_call_mode)
        self._add_persona_menu(menu)

        a_startup = menu.addAction(self._startup_menu_text())
        a_startup.setEnabled(startup_supported())
        a_startup.triggered.connect(self._toggle_startup)

        a_admin = menu.addAction(self._admin_startup_menu_text())
        a_admin.setEnabled(startup_supported())
        a_admin.triggered.connect(self._toggle_admin_startup)

        a_cfg = menu.addAction("설정 (마이크 / STT / 엔진)")
        a_cfg.triggered.connect(self.open_settings)

        a_logs = menu.addAction("로그 폴더 열기")
        a_logs.triggered.connect(self._open_log_folder)

        menu.addSeparator()
        a_quit = menu.addAction("종료")
        a_quit.triggered.connect(QApplication.instance().quit)
        menu.exec(global_pos)

    # ------------------------------------------------------------------
    # v1.0.0: Windows auto-start & log folder
    # ------------------------------------------------------------------

    def _startup_menu_text(self) -> str:
        if not startup_supported():
            return "Windows 시작 시 자동 실행 (Windows 전용)"
        return "Windows 시작 시 자동 실행: 켜짐" if is_startup_enabled() else "Windows 시작 시 자동 실행: 꺼짐"

    def _update_startup_tray_text(self) -> None:
        action = getattr(self, "a_startup_tray", None)
        if action is not None:
            action.setText(self._startup_menu_text())

    def _toggle_startup(self) -> None:
        enable = not is_startup_enabled()
        ok, message = set_startup_enabled(enable)
        if ok:
            logger.info("시작 프로그램 %s", "등록" if enable else "해제")
        else:
            logger.warning("시작 프로그램 변경 실패: %s", message)
        self.drawer.set_status(message)
        self._update_startup_tray_text()

    def _admin_startup_menu_text(self) -> str:
        label = "관리자 권한 자동 실행 (부팅 시 UAC 없음)"
        if not startup_supported():
            return f"{label} (Windows 전용)"
        return f"{label}: {'켜짐' if is_elevated_startup_enabled() else '꺼짐'}"

    def _toggle_admin_startup(self) -> None:
        enable = not is_elevated_startup_enabled()
        ok, message = set_elevated_startup_enabled(enable)
        (logger.info if ok else logger.warning)("관리자 자동 실행 %s: %s", "등록" if enable else "해제", message)
        self.drawer.set_status(message)
        # Not elevated: the change lands after the UAC prompt, so look again a little later.
        QTimer.singleShot(0, self._refresh_admin_startup)
        QTimer.singleShot(5000, self._refresh_admin_startup)

    def _refresh_admin_startup(self) -> None:
        # The elevated task replaces the plain Run entry: two entries would start YS AI twice.
        if is_elevated_startup_enabled() and is_startup_enabled():
            set_startup_enabled(False)
        self._update_startup_tray_text()
        action = getattr(self, "a_admin_tray", None)
        if action is not None:
            action.setText(self._admin_startup_menu_text())

    def _open_log_folder(self) -> None:
        folder = log_file_path(self.storage.data_dir).parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]  # Windows only
            else:
                webbrowser.open(folder.as_uri())
            self.drawer.set_status(f"로그 폴더를 열었습니다: {folder}")
        except Exception as exc:
            logger.warning("로그 폴더 열기 실패: %s", exc)
            self.drawer.set_status(f"로그 폴더를 열 수 없습니다: {exc}")

    def _toggle_roam(self) -> None:
        self.config["freeRoam"] = not self.config.get("freeRoam", False)
        save_config(self.config, self.storage)

    def _toggle_tts(self) -> None:
        self.config["ttsEnabled"] = not self.config.get("ttsEnabled", True)
        save_config(self.config, self.storage)


def _log_uncaught(exc_type, exc, tb) -> None:
    """Console-less .exe: unhandled exceptions would otherwise vanish."""
    logger.critical("처리되지 않은 예외", exc_info=(exc_type, exc, tb))
    sys.__excepthook__(exc_type, exc, tb)


def main() -> None:
    setup_app_logger(DATA_ROOT / "data")
    sys.excepthook = _log_uncaught
    logger.info("오버레이 v%s 시작", APP_VERSION)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.aboutToQuit.connect(lambda: logger.info("오버레이 종료"))
    overlay = JarvisOverlayApp()
    overlay.show()
    overlay.toggle_drawer()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
