"""YS AI — Sleek Floating Glass & Fluid-Core Desktop Overlay (PySide6).

Frameless, transparent, always-on-top luminous fluid orb directly over the Windows
desktop, paired with a modern frosted-glass HUD drawer, live mic level meter,
microphone selector, adaptive Korean STT, and Windows native TTS.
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
from typing import Any

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QObject,
    QPoint,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from backend.app_logging import get_logger, log_file_path, setup_app_logger
from backend.desktop_actions import (
    DESKTOP_ACTION_TYPES,
    TimerManager,
    execute_desktop_action,
    timer_done_message,
)
from backend.judgment_engine import judge_utterance
from backend.native_voice import (
    NativeVoiceRecorder,
    OfflineWakeListener,
    list_input_devices,
    speak_text_async,
)
from backend.startup import is_startup_enabled, set_startup_enabled
from backend.storage import LocalStorage
from backend.wake_word import (
    AssistantState,
    WakeWordStateMachine,
    build_wake_machine,
    LEGACY_CONFIG_WAKE_KEYS,
    WAKE_WORD_SETTING_KEY,
    default_wake_settings,
    is_openwakeword_available,
    load_shared_wake_settings,
    normalize_wake_settings,
    save_shared_wake_settings,
    wake_settings_from_legacy_config,
    wake_settings_to_config,
)

APP_VERSION = "1.0.0"
logger = get_logger("ys_ai.overlay")


def startup_supported() -> bool:
    return sys.platform == "win32"


WAKE_PROMPT_TEXT = "네, 말씀하세요..."
WAKE_TIMEOUT_POLL_MS = 500
WAKE_RELISTEN_DELAY_MS = 350
WAKE_SETTINGS_SYNC_MS = 2000  # pick up wake word changes made in the web UI (shared SQLite)
# Error recovery (Phase 3): hard failures (mic/module/judgment errors) back off
# 1.5s, 3s, 6s ... up to 30s so a broken microphone never makes the loop spin.
WAKE_ERROR_BACKOFF_BASE_MS = 1500
WAKE_ERROR_BACKOFF_MAX_MS = 30000
HARD_RECORDER_ERROR_PREFIXES = ("마이크 접근 실패", "마이크 모듈")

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


# ---------------------------------------------------------------------------
# Windows global hotkeys (user32.RegisterHotKey + QAbstractNativeEventFilter)
# ---------------------------------------------------------------------------

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
VK_W = 0x57

HOTKEY_LISTEN = 1  # Ctrl+Alt+Space: start/stop voice capture
HOTKEY_WAKE = 2  # Ctrl+Alt+W: wake word standby ON/OFF
GLOBAL_HOTKEYS = (
    (HOTKEY_LISTEN, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE, "Ctrl+Alt+Space"),
    (HOTKEY_WAKE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_W, "Ctrl+Alt+W"),
)


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    """System-wide hotkeys without extra packages.

    On non-Windows platforms (e.g. the Ubuntu CI) everything is a silent no-op.
    A hotkey already taken by another app is skipped and reported in ``failed``;
    it never raises.
    """

    def __init__(self, on_hotkey, user32: Any = None, platform: str | None = None):
        super().__init__()
        self.on_hotkey = on_hotkey
        self.registered: list[int] = []
        self.failed: list[str] = []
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
            try:
                ok = bool(self._user32.RegisterHotKey(None, hotkey_id, modifiers, vk))
            except Exception:
                ok = False
            if ok:
                self.registered.append(hotkey_id)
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
    def __init__(self, config: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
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

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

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
        self.engine_combo.addItem("Google Gemini 2.5 Flash (무료 티어 API)", "gemini")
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
        layout.addLayout(btn_row)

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
            "wakeWordEnabled": settings["enabled"],
            "wakeWords": settings["wakeWords"],
            "wakeWordSensitivity": settings["sensitivity"],
            "wakeWordEngine": settings["engine"],
        }


class SleekGlassDrawer(QWidget):
    """Modern frosted-glass floating assistant panel docked beside the orb."""

    command_submitted = Signal(str)
    mic_toggled = Signal()
    action_triggered = Signal(dict)
    settings_requested = Signal()

    SAMPLES = [
        ("일정 · 회의록", "내일 오후 3시에 팀 디자인 미팅 일정 잡아주고 회의록 템플릿도 만들어줘"),
        ("메일 초안", "김팀장에게 오늘 배포 완료했다고 메일 초안 보내줘"),
        ("지출 기록", "오늘 점심 식사 1만 5천원 결제 가계부 시트에 기록해줘"),
        ("긴급 장애", "긴급! 결제 서버 오류 발생해서 바로 장애 대응 회의록 정리해줘"),
    ]

    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(388)
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)

        self.container = QFrame()
        self.container.setObjectName("glassShell")
        self.container.setStyleSheet(
            """
            #glassShell {
                background-color: rgba(15, 19, 28, 240);
                border: 1px solid rgba(255, 255, 255, 26);
                border-radius: 20px;
            }
            QLabel {
                color: #f1f5f9;
                font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
            }
            QLineEdit {
                background-color: rgba(255, 255, 255, 11);
                color: #f8fafc;
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 12px;
                padding: 9px 13px;
                font-size: 13px;
            }
            QLineEdit:focus {
                background-color: rgba(255, 255, 255, 16);
                border: 1px solid rgba(56, 189, 248, 180);
            }
            QPushButton {
                background-color: rgba(255, 255, 255, 12);
                color: #e2e8f0;
                border: 1px solid rgba(255, 255, 255, 18);
                border-radius: 10px;
                padding: 6px 11px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 24);
                color: #ffffff;
            }
            QPushButton#iconBtn {
                border-radius: 14px;
                padding: 0px;
                font-size: 13px;
                color: #94a3b8;
                background-color: rgba(255, 255, 255, 8);
                border: none;
            }
            QPushButton#iconBtn:hover {
                background-color: rgba(255, 255, 255, 22);
                color: #ffffff;
            }
            QPushButton#accentBtn {
                background-color: #38bdf8;
                color: #090d16;
                border: none;
                border-radius: 12px;
                font-weight: 700;
            }
            QPushButton#accentBtn:hover { background-color: #7dd3fc; }
            QProgressBar {
                background-color: rgba(255, 255, 255, 12);
                border: none;
                border-radius: 2px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #38bdf8, stop:1 #fb7185);
                border-radius: 2px;
            }
            QScrollArea { background: transparent; border: none; }
            """
        )

        shadow = QGraphicsDropShadowEffect(self.container)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 10)
        shadow.setColor(QColor(0, 0, 0, 150))
        self.container.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(12)

        # Minimal Header
        header = QHBoxLayout()
        header.setSpacing(8)

        self.dot = QLabel("●")
        self.dot.setStyleSheet("color: #38bdf8; font-size: 9px;")
        header.addWidget(self.dot)

        title = QLabel("YS AI")
        title.setStyleSheet("color: #f8fafc; font-weight: 700; font-size: 14px; letter-spacing: 0.4px;")
        header.addWidget(title)

        self.subtitle = QLabel("음성 비서")
        self.subtitle.setStyleSheet("color: #64748b; font-size: 12px;")
        header.addWidget(self.subtitle)
        header.addStretch()

        cfg_btn = QPushButton("⚙")
        cfg_btn.setObjectName("iconBtn")
        cfg_btn.setFixedSize(28, 28)
        cfg_btn.setToolTip("마이크 및 엔진 설정")
        cfg_btn.clicked.connect(self.settings_requested.emit)
        header.addWidget(cfg_btn)

        hide_btn = QPushButton("—")
        hide_btn.setObjectName("iconBtn")
        hide_btn.setFixedSize(28, 28)
        hide_btn.setToolTip("패널 접기")
        hide_btn.clicked.connect(self.hide)
        header.addWidget(hide_btn)
        layout.addLayout(header)

        # Status + live mic volume bar
        self.status_label = QLabel("오브를 클릭해 말씀하거나 아래에 입력하세요")
        self.status_label.setStyleSheet("color: #94a3b8; font-size: 12px;")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.level_bar = QProgressBar()
        self.level_bar.setRange(0, 100)
        self.level_bar.setValue(0)
        self.level_bar.setTextVisible(False)
        self.level_bar.setFixedHeight(4)
        layout.addWidget(self.level_bar)

        # Input row
        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("명령 입력 후 Enter…")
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

        # Quick command pills
        chips_row = QHBoxLayout()
        chips_row.setSpacing(6)
        for label, sample_text in self.SAMPLES:
            chip = QPushButton(label)
            chip.setStyleSheet(
                "QPushButton { font-size: 11px; padding: 5px 9px; color: #94a3b8; "
                "background: rgba(255,255,255,8); border: 1px solid rgba(255,255,255,14); border-radius: 14px; }"
                "QPushButton:hover { color: #f8fafc; background: rgba(255,255,255,20); }"
            )
            chip.clicked.connect(lambda _=False, t=sample_text: self._trigger_sample(t))
            chips_row.addWidget(chip)
        layout.addLayout(chips_row)

        # Scrollable Judgment Result Area
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setMaximumHeight(300)
        self.result_host = QWidget()
        self.result_host.setStyleSheet("background: transparent;")
        self.result_layout = QVBoxLayout(self.result_host)
        self.result_layout.setContentsMargins(0, 2, 0, 2)
        self.result_layout.setSpacing(10)
        self.scroll.setWidget(self.result_host)
        layout.addWidget(self.scroll)

        self._show_empty()
        outer.addWidget(self.container)

    def _submit_text(self) -> None:
        text = self.input_box.text().strip()
        if text:
            self.command_submitted.emit(text)

    def _trigger_sample(self, text: str) -> None:
        self.input_box.setText(text)
        self.command_submitted.emit(text)

    def set_audio_level(self, level: float) -> None:
        self.level_bar.setValue(int(max(0, min(100, level * 100))))

    def set_status(self, text: str, is_listening: bool = False) -> None:
        self.status_label.setText(text)
        self.dot.setStyleSheet(f"color: {'#fb7185' if is_listening else '#38bdf8'}; font-size: 9px;")
        self.mic_btn.setText("중지" if is_listening else "음성")
        if is_listening:
            self.mic_btn.setStyleSheet(
                "background-color: rgba(251, 113, 133, 45); border: 1px solid #fb7185; color: #ffe4e6; border-radius: 12px;"
            )
        else:
            self.mic_btn.setStyleSheet("")
            self.level_bar.setValue(0)

    def _clear_results(self) -> None:
        while self.result_layout.count():
            item = self.result_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _show_empty(self) -> None:
        self._clear_results()
        lbl = QLabel("말씀하신 내용을 분석해 요약과 실행 카드를 보여드립니다.")
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: #64748b; font-size: 12px; padding: 12px 2px;")
        self.result_layout.addWidget(lbl)

    def show_judgment(self, result: dict[str, Any]) -> None:
        self._clear_results()

        intent_lbl = result.get("intentLabel", result.get("intent", ""))
        urgency_lbl = result.get("urgencyLabel", result.get("urgency", ""))
        conf_pct = int(round(float(result.get("confidence", 0.85)) * 100))

        # Summary card
        summary_card = QFrame()
        summary_card.setStyleSheet(
            "QFrame { background: rgba(255, 255, 255, 8); border: 1px solid rgba(255, 255, 255, 16); border-radius: 14px; }"
        )
        sc_layout = QVBoxLayout(summary_card)
        sc_layout.setContentsMargins(14, 12, 14, 12)
        sc_layout.setSpacing(6)

        meta_row = QHBoxLayout()
        pill = QLabel(f"{intent_lbl} · {urgency_lbl}")
        pill.setStyleSheet(
            "color: #38bdf8; background: rgba(56, 189, 248, 22); border: none; "
            "border-radius: 8px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
        )
        meta_row.addWidget(pill)
        meta_row.addStretch()
        conf = QLabel(f"{conf_pct}%")
        conf.setStyleSheet("color: #64748b; font-size: 11px; border: none; background: transparent;")
        meta_row.addWidget(conf)
        sc_layout.addLayout(meta_row)

        summary = QLabel(result.get("summary", ""))
        summary.setWordWrap(True)
        summary.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: 700; border: none; background: transparent;")
        sc_layout.addWidget(summary)

        reply = QLabel(result.get("reply_text", ""))
        reply.setWordWrap(True)
        reply.setStyleSheet("color: #cbd5e1; font-size: 12px; border: none; background: transparent;")
        sc_layout.addWidget(reply)

        self.result_layout.addWidget(summary_card)

        for action in result.get("actions", []):
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background: rgba(255, 255, 255, 6); border: 1px solid rgba(255, 255, 255, 14); border-radius: 12px; }"
            )
            card_layout = QHBoxLayout(card)
            card_layout.setContentsMargins(12, 10, 12, 10)
            card_layout.setSpacing(10)

            info = QVBoxLayout()
            info.setSpacing(2)
            p_lbl = QLabel(action.get("plugin", "ACTION"))
            p_lbl.setStyleSheet("color: #7dd3fc; font-size: 10px; font-weight: 600; border: none; background: transparent;")
            t_lbl = QLabel(action.get("title", "작업"))
            t_lbl.setStyleSheet("color: #f8fafc; font-size: 12px; font-weight: 600; border: none; background: transparent;")
            d_lbl = QLabel(action.get("detail", ""))
            d_lbl.setStyleSheet("color: #64748b; font-size: 11px; border: none; background: transparent;")
            info.addWidget(p_lbl)
            info.addWidget(t_lbl)
            info.addWidget(d_lbl)
            card_layout.addLayout(info, 1)

            run_btn = QPushButton("실행")
            run_btn.setObjectName("accentBtn")
            run_btn.setFixedSize(56, 30)

            def _on_click(_=False, act=action, btn=run_btn):
                btn.setText("완료")
                btn.setEnabled(False)
                btn.setStyleSheet(
                    "background: rgba(16,185,129,35); border: 1px solid rgba(16,185,129,120); "
                    "color: #6ee7b7; border-radius: 10px; font-weight: 600;"
                )
                self.action_triggered.emit(act)

            run_btn.clicked.connect(_on_click)
            card_layout.addWidget(run_btn)
            self.result_layout.addWidget(card)

        self.result_layout.addStretch()
        self.adjustSize()


class JarvisOverlayApp(QWidget):
    """Sleek floating translucent luminous fluid orb over the Windows desktop."""

    ORB_SIZE = 132

    def __init__(self):
        super().__init__()
        self.storage = LocalStorage(DATA_ROOT)
        self.config = load_config(self.storage)
        self.signals = WorkerSignals()

        self.mode = "standby"  # standby | listening | analyzing
        self.t = 0.0
        self.halo_angle = 0.0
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
        self.setToolTip(
            "클릭: 음성 인식 · 더블클릭: 패널 열기/접기 · 드래그: 이동 · 우클릭: 메뉴\n"
            "Ctrl+Alt+Space: 즉시 음성 인식 · Ctrl+Alt+W: 호출어 대기 켜기/끄기"
        )

        self.drawer = SleekGlassDrawer()
        self.drawer.command_submitted.connect(self.run_judgment)
        self.drawer.mic_toggled.connect(self.toggle_listening)
        self.drawer.action_triggered.connect(self.execute_action)
        self.drawer.settings_requested.connect(self.open_settings)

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

        # Desktop commands (app launch / search / timers / history queries)
        self.timers = TimerManager()

        self.recorder = self._build_recorder()

        # Wake word (Phase 2/3). Listen sources:
        #   "manual"  = orb click / menu (Phase 1 behaviour)
        #   "wake"    = transcript-engine standby loop (records + STT, re-armed continuously)
        #   "command" = one follow-up command capture after an offline (openWakeWord) detection
        self._offline_disabled = False  # set when the offline engine failed at runtime
        self.wake_sm = self._build_wake_machine()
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
        if failed:
            logger.warning("글로벌 단축키 등록 실패(다른 프로그램이 사용 중): %s", ", ".join(failed))
            self.drawer.set_status(
                f"단축키 {', '.join(failed)}는 다른 프로그램이 사용 중이라 등록하지 못했습니다."
            )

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
            if self.recorder.is_recording and self._listen_source in ("wake", "command"):
                self.recorder.stop()
            self.drawer.set_status("호출어 대기를 껐습니다. (웹 설정에서 변경됨)")
        elif self._wake_enabled():
            self._schedule_wake_listen()
        return True

    def _build_wake_machine(self) -> WakeWordStateMachine:
        return build_overlay_wake_machine(self.config, force_transcript=self._offline_disabled)

    def _rebuild_wake_machine(self) -> None:
        """Apply new settings: fresh state machine, offline listener restarted if needed."""
        self._stop_offline_listener()
        self.wake_sm = self._build_wake_machine()
        self._wake_error_streak = 0
        self._wake_resume_at = 0.0

    def _wake_enabled(self) -> bool:
        return bool(self.config.get("wakeWordEnabled", False))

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
            if self.recorder.is_recording and self._listen_source in ("wake", "command"):
                self.recorder.stop()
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
        words = self.config.get("wakeWords") or default_wake_settings()["wakeWords"]
        return f"호출어 대기 중 — \"{words[0]}\"라고 불러 주세요"

    def _wake_menu_text(self) -> str:
        return "호출어 대기: 켜짐" if self._wake_enabled() else "호출어 대기: 꺼짐"

    def _update_wake_tray_text(self) -> None:
        action = getattr(self, "a_wake_tray", None)
        if action is not None:
            action.setText(self._wake_menu_text())

    def _schedule_wake_listen(self, delay_ms: int = WAKE_RELISTEN_DELAY_MS) -> None:
        if self._wake_enabled():
            QTimer.singleShot(delay_ms, self._start_wake_listen)

    def _start_wake_listen(self) -> None:
        """(Re)arm wake word listening while idle (offline listener or STT standby loop)."""
        if not self._wake_enabled() or self.recorder.is_recording:
            return
        if self.mode != "standby" or self.wake_sm.state == AssistantState.SPEAKING:
            return
        remaining = self._wake_resume_at - time.monotonic()
        if remaining > 0:  # error backoff in effect
            QTimer.singleShot(int(remaining * 1000) + 10, self._start_wake_listen)
            return
        if self._uses_offline_engine():
            self._listen_source = "wake"
            self._ensure_offline_listener()
            return
        self._listen_source = "wake"
        self._wake_capture_started = time.monotonic()
        self.recorder = self._build_recorder()
        self.mode = "wake"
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

    def _check_wake_timeout(self) -> None:
        if not self._wake_enabled():
            return
        if self.recorder.is_recording and self._listen_source in ("wake", "command"):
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
        # "ignored" -> stay quietly in standby; the loop re-arms on recording_done.

    def _show_wake_prompt(self) -> None:
        self.drawer.set_status(WAKE_PROMPT_TEXT)
        if not self.drawer.isVisible():
            self.drawer.show()
            self._dock_drawer()
        QApplication.beep()

    def _on_tts_started(self) -> None:
        self._pause_offline_listener()
        self.wake_sm.on_tts_start()

    def _on_tts_finished(self) -> None:
        if self.wake_sm.state == AssistantState.SPEAKING:
            self.wake_sm.on_tts_end()
        self._schedule_wake_listen()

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
        self.a_startup_tray = QAction(self._startup_menu_text(), self)
        self.a_startup_tray.setEnabled(startup_supported())
        self.a_startup_tray.triggered.connect(self._toggle_startup)
        a_logs = QAction("로그 폴더 열기", self)
        a_logs.triggered.connect(self._open_log_folder)
        a_quit = QAction("종료", self)
        a_quit.triggered.connect(QApplication.instance().quit)
        menu.addAction(a_hud)
        menu.addAction(a_mic)
        menu.addAction(self.a_wake_tray)
        menu.addAction(self.a_startup_tray)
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
        if self.config.get("ttsEnabled", True):
            speak_text_async(
                message,
                on_start=self.signals.tts_started.emit,
                on_end=self.signals.tts_finished.emit,
            )

    def _speak_result(self, message: str) -> None:
        """Read out query answers etc. through the same TTS echo-guarded path."""
        if self.config.get("ttsEnabled", True) and message:
            speak_text_async(
                message,
                on_start=self.signals.tts_started.emit,
                on_end=self.signals.tts_finished.emit,
            )

    def execute_action(self, action: dict[str, Any]) -> None:
        action_type = action.get("type")
        payload = action.get("payload") or {}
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
            self.drawer.set_status(message if result.get("ok") else f"실행 실패: {message}")
            if result.get("ok") and action_type == "query_history":
                self._speak_result(message)
            return
        try:
            if action_type == "doc_create":
                saved = self.storage.save_markdown_note(
                    payload.get("title") or action.get("title") or "음성 메모",
                    payload.get("content") or "",
                    payload.get("createdAt"),
                )
                self.drawer.set_status(f"마크다운 파일 저장 완료: {saved.name}")
            elif action_type == "sheet_append":
                saved = self.storage.append_expense_csv(
                    payload.get("date") or "",
                    payload.get("category") or "일반",
                    payload.get("amount") or 0,
                    payload.get("memo") or "",
                )
                self.drawer.set_status(f"CSV 시트 기록 완료: {saved.name}")
            elif action_type == "calendar_create":
                saved = self.storage.save_ics_event(
                    payload.get("title") or action.get("title") or "새 일정",
                    payload.get("datetime"),
                    payload.get("description") or "",
                )
                open_google_calendar(payload, action.get("title", ""))
                self.drawer.set_status(f".ics 저장 및 캘린더 열기 완료: {saved.name}")
            elif action_type == "email_draft":
                open_gmail_draft(payload, action.get("title", ""))
                self.drawer.set_status("Gmail 초안 창을 열었습니다.")
        except Exception as exc:
            logger.exception("액션 실행 오류 (type=%s)", action_type)
            self.drawer.set_status(f"실행 오류: {exc}")

    def open_settings(self) -> None:
        dlg = SettingsDialog(self.config, self)
        if dlg.exec() == QDialog.Accepted:
            was_enabled = self._wake_enabled()
            self.config.update(dlg.get_values())
            save_config(self.config, self.storage)
            self._offline_disabled = False  # let a newly chosen/installed engine be retried
            self._rebuild_wake_machine()
            self._update_wake_tray_text()
            if was_enabled and not self._wake_enabled() and self._listen_source in ("wake", "command"):
                if self.recorder.is_recording:
                    self.recorder.stop()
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
        # Wake word OFF, or an explicit orb click: behave exactly like Phase 1.
        if not self._wake_enabled() or self._listen_source == "manual":
            self.drawer.input_box.setText(text)
            self.run_judgment(text)
            return
        self._handle_wake_transcript(text)

    def _on_judgment_ready(self, result: dict[str, Any]) -> None:
        self.mode = "standby"
        self._note_wake_success()
        self.wake_sm.finish_processing(has_tts=False)
        self.drawer.show_judgment(result)
        self.drawer.set_status("판단이 완료되었습니다")
        self._dock_drawer()
        reply = (result.get("reply_text") or "").strip()
        if self.config.get("ttsEnabled", True) and reply:
            speak_text_async(
                reply,
                on_start=self.signals.tts_started.emit,
                on_end=self.signals.tts_finished.emit,
            )
        else:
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
        if not (self._wake_enabled() and source == "wake" and not hard):
            self.drawer.set_status(msg, is_listening=False)

        if not self._wake_enabled():
            return
        if hard:
            # Judgment failures and mic/device failures: re-arm with exponential backoff so a
            # broken microphone cannot make the loop spin.
            delay = self._wake_backoff_ms()
            self.drawer.set_status(f"{msg} — {delay / 1000:.1f}초 후 호출어 대기를 다시 시작합니다.")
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
        self._schedule_wake_listen()

    def _tick_animation(self) -> None:
        speed = 2.4 if self.mode == "listening" else (3.0 if self.mode == "analyzing" else 1.0)
        self.t += 0.045 * speed
        self.halo_angle = (self.halo_angle + 0.9 * speed) % 360.0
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
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        energy = self.audio_level if self.mode == "listening" else (0.35 if self.mode == "analyzing" else 0.08)

        if self.mode == "listening":
            c1, c2 = QColor(251, 113, 133), QColor(251, 191, 36)
        elif self.mode == "analyzing":
            c1, c2 = QColor(129, 140, 248), QColor(56, 189, 248)
        else:
            c1, c2 = QColor(56, 189, 248), QColor(125, 211, 252)

        sphere_r = 42.0 + (2.0 if self._hovered else 0.0) + energy * 4.0

        # Soft diffused ambient aura
        aura = QRadialGradient(cx, cy, sphere_r + 22.0)
        aura.setColorAt(0.0, QColor(c1.red(), c1.green(), c1.blue(), int(70 + energy * 75)))
        aura.setColorAt(0.6, QColor(c1.red(), c1.green(), c1.blue(), int(22 + energy * 30)))
        aura.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(aura)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QRectF(cx - sphere_r - 22, cy - sphere_r - 22, (sphere_r + 22) * 2, (sphere_r + 22) * 2))

        # Subtle precision 1px orbital halo
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.halo_angle)
        halo_r = sphere_r + 7.5
        halo_pen = QPen(QColor(c2.red(), c2.green(), c2.blue(), 110), 1.2)
        halo_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(halo_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawArc(QRectF(-halo_r, -halo_r, halo_r * 2, halo_r * 2), 20 * 16, 110 * 16)
        painter.drawArc(QRectF(-halo_r, -halo_r, halo_r * 2, halo_r * 2), 200 * 16, 95 * 16)
        painter.restore()

        # Smoked obsidian glass sphere
        clip = QPainterPath()
        clip.addEllipse(QRectF(cx - sphere_r, cy - sphere_r, sphere_r * 2, sphere_r * 2))

        base_grad = QRadialGradient(cx - sphere_r * 0.28, cy - sphere_r * 0.32, sphere_r * 1.45)
        base_grad.setColorAt(0.0, QColor(34, 46, 68, 245))
        base_grad.setColorAt(0.55, QColor(14, 20, 32, 248))
        base_grad.setColorAt(1.0, QColor(8, 12, 20, 252))
        painter.setBrush(base_grad)
        painter.setPen(Qt.NoPen)
        painter.drawPath(clip)

        # Fluid overlapping plasma wave ribbons clipped inside sphere
        painter.save()
        painter.setClipPath(clip)
        for layer, (amp, freq, phase_mul, alpha, col) in enumerate(
            [
                (10.0 + energy * 14.0, 0.065, 1.0, 95, c1),
                (7.5 + energy * 12.0, 0.085, -1.35, 85, c2),
                (5.5 + energy * 10.0, 0.11, 1.8, 70, QColor(255, 255, 255)),
            ]
        ):
            wave_path = QPainterPath()
            start_x = cx - sphere_r - 2
            end_x = cx + sphere_r + 2
            base_y = cy + 6.0 - layer * 4.0
            wave_path.moveTo(start_x, cy + sphere_r + 4)
            step = 3
            x = start_x
            while x <= end_x:
                y = base_y + math.sin((x - cx) * freq + self.t * phase_mul + layer * 1.4) * amp
                wave_path.lineTo(x, y)
                x += step
            wave_path.lineTo(end_x, cy + sphere_r + 4)
            wave_path.closeSubpath()

            wg = QLinearGradient(cx, cy - sphere_r, cx, cy + sphere_r)
            wg.setColorAt(0.0, QColor(col.red(), col.green(), col.blue(), alpha))
            wg.setColorAt(1.0, QColor(col.red(), col.green(), col.blue(), 12))
            painter.setBrush(wg)
            painter.setPen(Qt.NoPen)
            painter.drawPath(wave_path)

        # Top-left glass specular highlight
        spec = QRadialGradient(cx - sphere_r * 0.35, cy - sphere_r * 0.42, sphere_r * 0.65)
        spec.setColorAt(0.0, QColor(255, 255, 255, 65))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(spec)
        painter.drawEllipse(QRectF(cx - sphere_r, cy - sphere_r, sphere_r * 2, sphere_r * 2))
        painter.restore()

        # Crisp 1px glass rim border
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 58 if self._hovered else 38), 1.2))
        painter.drawEllipse(QRectF(cx - sphere_r, cy - sphere_r, sphere_r * 2, sphere_r * 2))

        # Minimal 5-bar centered voice glyph (clean, no cheesy text)
        bar_offsets = [-12, -6, 0, 6, 12]
        for idx, ox in enumerate(bar_offsets):
            center_weight = 1.0 - abs(idx - 2) * 0.25
            if self.mode == "listening":
                bh = 6.0 + (6.0 + 18.0 * max(0.25, self.audio_level)) * center_weight * (
                    0.6 + 0.4 * abs(math.sin(self.t * 2.6 + idx * 0.9))
                )
            elif self.mode == "analyzing":
                bh = 6.0 + 12.0 * abs(math.sin(self.t * 2.2 + idx * 0.7))
            else:
                bh = 6.0 + 6.0 * center_weight + math.sin(self.t + idx * 0.6) * 2.0

            bar_pen = QPen(QColor(248, 250, 252, 235), 2.6)
            bar_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(bar_pen)
            painter.drawLine(int(cx + ox), int(cy - bh / 2), int(cx + ox), int(cy + bh / 2))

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
            if not self._drag_moved:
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

        a_startup = menu.addAction(self._startup_menu_text())
        a_startup.setEnabled(startup_supported())
        a_startup.triggered.connect(self._toggle_startup)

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
