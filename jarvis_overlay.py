"""J.A.R.V.I.S. Floating Desktop HUD Overlay (PySide6).

Renders a frameless, transparent, always-on-top animated Arc-Reactor orb directly
over the Windows desktop. Supports dragging, gentle floating / free-roam movement,
native Korean microphone STT, native Windows TTS, and an expandable floating HUD
panel for intent judgment and plugin actions.
"""

from __future__ import annotations

import json
import math
import sys
import threading
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer, Signal, QObject
from PySide6.QtGui import (
    QAction,
    QColor,
    QConicalGradient,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from backend.judgment_engine import judge_utterance
from backend.native_voice import NativeVoiceRecorder, speak_text_async
from backend.storage import LocalStorage


def get_data_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DATA_ROOT = get_data_root()
CONFIG_PATH = DATA_ROOT / "data" / "config.json"


def load_config() -> dict[str, Any]:
    defaults = {
        "engine": "local",
        "ollamaModel": "gemma3",
        "geminiApiKey": "",
        "ttsEnabled": True,
        "freeRoam": False,
    }
    try:
        if CONFIG_PATH.exists():
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            defaults.update(saved)
    except Exception:
        pass
    return defaults


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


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


class SettingsDialog(QDialog):
    def __init__(self, config: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("J.A.R.V.I.S. // SYSTEM CONFIG")
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setMinimumWidth(380)
        self.setStyleSheet(
            """
            QDialog { background-color: #071426; color: #e6f7ff; font-family: 'Malgun Gothic', sans-serif; }
            QLabel { color: #8fb4cc; font-size: 12px; }
            QComboBox, QLineEdit {
                background-color: #030b18; color: #e6f7ff; border: 1px solid #1e6c8a;
                border-radius: 6px; padding: 7px 10px; font-size: 13px;
            }
            QPushButton {
                background-color: #0c3b54; color: #e6f7ff; border: 1px solid #00e5ff;
                border-radius: 6px; padding: 7px 16px; font-weight: bold;
            }
            QPushButton:hover { background-color: #12587a; }
            """
        )

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        layout.addWidget(QLabel("판단 엔진 선택 (무료)"))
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

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("취소")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("저장")
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def get_values(self) -> dict[str, Any]:
        return {
            "engine": self.engine_combo.currentData(),
            "ollamaModel": self.ollama_input.text().strip() or "gemma3",
            "geminiApiKey": self.gemini_input.text().strip(),
        }


class JarvisHudDrawer(QWidget):
    """Floating translucent HUD drawer docked beside the Arc-Reactor orb."""

    command_submitted = Signal(str)
    mic_toggled = Signal()
    action_triggered = Signal(dict)
    settings_requested = Signal()

    SAMPLES = [
        ("일정+회의록", "내일 오후 3시에 팀 디자인 미팅 일정 잡아주고 회의록 템플릿도 만들어줘"),
        ("메일 초안", "김팀장에게 오늘 배포 완료했다고 메일 초안 보내줘"),
        ("지출 기록", "오늘 점심 식사 1만 5천원 결제 가계부 시트에 기록해줘"),
        ("긴급 장애", "긴급! 결제 서버 오류 발생해서 바로 장애 대응 회의록 정리해줘"),
    ]

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(400)
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self.container = QFrame()
        self.container.setObjectName("hudContainer")
        self.container.setStyleSheet(
            """
            #hudContainer {
                background-color: rgba(5, 16, 34, 232);
                border: 1px solid rgba(0, 229, 255, 160);
                border-radius: 12px;
            }
            QLabel { color: #e6f7ff; font-family: 'Malgun Gothic', 'Segoe UI', sans-serif; }
            QLineEdit {
                background-color: rgba(2, 9, 20, 220);
                color: #e6f7ff;
                border: 1px solid rgba(0, 229, 255, 110);
                border-radius: 6px;
                padding: 8px 10px;
                font-size: 13px;
            }
            QLineEdit:focus { border: 1px solid #00e5ff; }
            QPushButton {
                background-color: rgba(0, 229, 255, 24);
                color: #e6f7ff;
                border: 1px solid rgba(0, 229, 255, 110);
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: rgba(0, 229, 255, 55);
                border-color: #00e5ff;
            }
            QScrollArea { background: transparent; border: none; }
            """
        )

        layout = QVBoxLayout(self.container)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)

        # Header row
        header = QHBoxLayout()
        title = QLabel("J.A.R.V.I.S. // VOICE HUD")
        title.setStyleSheet("color: #00e5ff; font-weight: bold; font-size: 13px; letter-spacing: 1px;")
        header.addWidget(title)
        header.addStretch()

        cfg_btn = QPushButton("설정")
        cfg_btn.setFixedHeight(26)
        cfg_btn.clicked.connect(self.settings_requested.emit)
        header.addWidget(cfg_btn)

        hide_btn = QPushButton("접기")
        hide_btn.setFixedHeight(26)
        hide_btn.clicked.connect(self.hide)
        header.addWidget(hide_btn)
        layout.addLayout(header)

        # Status line
        self.status_label = QLabel("STANDBY // 코어를 클릭해 말씀하거나 아래에 입력하세요")
        self.status_label.setStyleSheet("color: #8fb4cc; font-size: 11px;")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        # Input row
        input_row = QHBoxLayout()
        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("음성 명령 또는 텍스트 입력 후 Enter…")
        self.input_box.returnPressed.connect(self._submit_text)
        input_row.addWidget(self.input_box, 1)

        self.mic_btn = QPushButton("🎙️ 듣기")
        self.mic_btn.setFixedHeight(34)
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        input_row.addWidget(self.mic_btn)

        send_btn = QPushButton("판단")
        send_btn.setFixedHeight(34)
        send_btn.clicked.connect(self._submit_text)
        input_row.addWidget(send_btn)
        layout.addLayout(input_row)

        # Quick command chips
        chips_row = QHBoxLayout()
        chips_row.setSpacing(6)
        for label, sample_text in self.SAMPLES:
            chip = QPushButton(label)
            chip.setStyleSheet(
                "QPushButton { font-size: 11px; padding: 4px 8px; color: #8fb4cc; "
                "background: rgba(0,229,255,14); border: 1px solid rgba(0,229,255,65); }"
                "QPushButton:hover { color: #ffffff; border-color: #00e5ff; }"
            )
            chip.clicked.connect(lambda _=False, t=sample_text: self._trigger_sample(t))
            chips_row.addWidget(chip)
        layout.addLayout(chips_row)

        # Scrollable Judgment Result Area
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setMaximumHeight(310)
        self.result_host = QWidget()
        self.result_host.setStyleSheet("background: transparent;")
        self.result_layout = QVBoxLayout(self.result_host)
        self.result_layout.setContentsMargins(0, 2, 0, 2)
        self.result_layout.setSpacing(8)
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

    def set_status(self, text: str, is_listening: bool = False) -> None:
        self.status_label.setText(text)
        self.mic_btn.setText("⏹ 중지" if is_listening else "🎙️ 듣기")
        if is_listening:
            self.mic_btn.setStyleSheet(
                "background-color: rgba(255, 59, 92, 95); border: 1px solid #ff3b5c; color: #ffffff;"
            )
        else:
            self.mic_btn.setStyleSheet("")

    def _clear_results(self) -> None:
        while self.result_layout.count():
            item = self.result_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _show_empty(self) -> None:
        self._clear_results()
        lbl = QLabel("음성을 인식하면 의도·긴급도·실행 가능한 액션 카드가 여기에 표시됩니다.")
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: #567a94; font-size: 12px; padding: 14px 4px;")
        self.result_layout.addWidget(lbl)

    def show_judgment(self, result: dict[str, Any]) -> None:
        self._clear_results()

        intent_lbl = result.get("intentLabel", result.get("intent", ""))
        urgency_lbl = result.get("urgencyLabel", result.get("urgency", ""))
        conf_pct = int(round(float(result.get("confidence", 0.85)) * 100))

        meta = QLabel(f"[{intent_lbl}]  긴급도: {urgency_lbl}  ·  신뢰도 {conf_pct}% ({result.get('engine', 'local')})")
        meta.setStyleSheet("color: #00e5ff; font-size: 11px; font-weight: bold;")
        self.result_layout.addWidget(meta)

        summary = QLabel(result.get("summary", ""))
        summary.setWordWrap(True)
        summary.setStyleSheet("color: #ffffff; font-size: 13px; font-weight: bold;")
        self.result_layout.addWidget(summary)

        reasoning = QLabel(result.get("reasoning", ""))
        reasoning.setWordWrap(True)
        reasoning.setStyleSheet(
            "color: #a9cbe0; font-size: 12px; background: rgba(2,10,22,190); "
            "border-left: 2px solid #00e5ff; padding: 6px 8px;"
        )
        self.result_layout.addWidget(reasoning)

        reply = QLabel(f"J.A.R.V.I.S.: {result.get('reply_text', '')}")
        reply.setWordWrap(True)
        reply.setStyleSheet("color: #d8f4ff; font-size: 12px; padding: 4px 2px;")
        self.result_layout.addWidget(reply)

        for action in result.get("actions", []):
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background: rgba(3, 14, 30, 210); border: 1px solid rgba(0,229,255,95); border-radius: 8px; }"
            )
            card_layout = QHBoxLayout(card)
            card_layout.setContentsMargins(10, 8, 10, 8)

            info = QVBoxLayout()
            p_lbl = QLabel(action.get("plugin", "ACTION"))
            p_lbl.setStyleSheet("color: #f59e0b; font-size: 10px; font-weight: bold; border: none; background: transparent;")
            t_lbl = QLabel(action.get("title", "작업"))
            t_lbl.setStyleSheet("color: #ffffff; font-size: 12px; font-weight: bold; border: none; background: transparent;")
            d_lbl = QLabel(action.get("detail", ""))
            d_lbl.setStyleSheet("color: #8fb4cc; font-size: 11px; border: none; background: transparent;")
            info.addWidget(p_lbl)
            info.addWidget(t_lbl)
            info.addWidget(d_lbl)
            card_layout.addLayout(info, 1)

            run_btn = QPushButton("실행")
            run_btn.setFixedWidth(58)

            def _on_click(_=False, act=action, btn=run_btn):
                btn.setText("완료")
                btn.setEnabled(False)
                btn.setStyleSheet("background: rgba(16,185,129,60); border: 1px solid #10b981; color: #6ee7b7;")
                self.action_triggered.emit(act)

            run_btn.clicked.connect(_on_click)
            card_layout.addWidget(run_btn)
            self.result_layout.addWidget(card)

        self.result_layout.addStretch()
        self.adjustSize()


class JarvisOverlayApp(QWidget):
    """Floating 60 FPS transparent Arc-Reactor Orb that lives directly on top of the desktop."""

    ORB_SIZE = 188

    def __init__(self):
        super().__init__()
        self.storage = LocalStorage(DATA_ROOT)
        self.config = load_config()
        self.signals = WorkerSignals()

        self.mode = "standby"  # standby | listening | analyzing
        self.angle_outer = 0.0
        self.angle_mid = 0.0
        self.angle_inner = 0.0
        self.pulse_phase = 0.0
        self.audio_level = 0.0
        self.target_audio_level = 0.0

        # Floating / dragging physics
        self._dragging = False
        self._drag_moved = False
        self._drag_offset = QPoint()
        self._base_y = 0.0
        self._vel_x = 1.15
        self._vel_y = 0.75

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(self.ORB_SIZE, self.ORB_SIZE)
        self.setCursor(QCursor(Qt.OpenHandCursor))
        self.setToolTip("클릭: 음성 명령 · 더블클릭: HUD 열기/접기 · 드래그: 이동 · 우클릭: 메뉴")

        self.drawer = JarvisHudDrawer()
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

        self.recorder = NativeVoiceRecorder(
            on_level=self.signals.audio_level.emit,
            on_transcript=self.signals.transcript_ready.emit,
            on_status=self.signals.status_text.emit,
            on_error=self.signals.error_text.emit,
            on_done=self.signals.recording_done.emit,
        )

        self._place_initial_position()
        self._setup_tray()

        # 60 FPS animation timer
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick_animation)
        self.timer.start(16)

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
        p.setPen(QPen(QColor("#00e5ff"), 3))
        p.setBrush(QColor("#06182e"))
        p.drawEllipse(4, 4, 24, 24)
        p.end()

        self.tray = QSystemTrayIcon(QIcon(pix), self)
        self.tray.setToolTip("J.A.R.V.I.S. Voice AI")
        menu = QMenu()
        a_hud = QAction("HUD 열기 / 접기", self)
        a_hud.triggered.connect(self.toggle_drawer)
        a_mic = QAction("음성 명령 듣기", self)
        a_mic.triggered.connect(self.toggle_listening)
        a_quit = QAction("종료", self)
        a_quit.triggered.connect(QApplication.instance().quit)
        menu.addAction(a_hud)
        menu.addAction(a_mic)
        menu.addSeparator()
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.show()

    def _dock_drawer(self) -> None:
        if not self.drawer.isVisible():
            return
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else QRectF(0, 0, 1920, 1080).toRect()

        dw = self.drawer.width()
        dh = self.drawer.height()

        # Place drawer to the left of the orb if room, otherwise to the right
        if self.x() - dw - 10 >= geo.left():
            dx = self.x() - dw - 10
        else:
            dx = min(geo.right() - dw, self.x() + self.ORB_SIZE + 10)

        dy = max(geo.top() + 10, min(geo.bottom() - dh - 10, self.y() + (self.ORB_SIZE - dh) // 2))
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
            self.recorder.stop()
            return
        self.mode = "listening"
        if not self.drawer.isVisible():
            self.drawer.show()
            self._dock_drawer()
        self.drawer.set_status("LISTENING // 말씀해 주세요…", is_listening=True)
        self.recorder.start()

    def run_judgment(self, transcript: str) -> None:
        cleaned = (transcript or "").strip()
        if not cleaned:
            return
        self.mode = "analyzing"
        self.drawer.set_status("ANALYZING // 발화 의도와 액션을 판단 중…", is_listening=False)

        def _worker() -> None:
            try:
                res = judge_utterance(
                    cleaned,
                    engine=self.config.get("engine", "local"),
                    gemini_api_key=self.config.get("geminiApiKey", ""),
                    ollama_model=self.config.get("ollamaModel", "gemma3"),
                )
                self.storage.save_judgment(res)
                self.signals.judgment_ready.emit(res)
            except Exception as exc:
                self.signals.error_text.emit(str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def execute_action(self, action: dict[str, Any]) -> None:
        action_type = action.get("type")
        payload = action.get("payload") or {}
        try:
            if action_type == "doc_create":
                saved = self.storage.save_markdown_note(
                    payload.get("title") or action.get("title") or "음성 메모",
                    payload.get("content") or "",
                    payload.get("createdAt"),
                )
                self.drawer.set_status(f"SAVED // 마크다운 저장 완료: {saved.name}")
            elif action_type == "sheet_append":
                saved = self.storage.append_expense_csv(
                    payload.get("date") or "",
                    payload.get("category") or "일반",
                    payload.get("amount") or 0,
                    payload.get("memo") or "",
                )
                self.drawer.set_status(f"SAVED // CSV 시트 기록 완료: {saved.name}")
            elif action_type == "calendar_create":
                saved = self.storage.save_ics_event(
                    payload.get("title") or action.get("title") or "새 일정",
                    payload.get("datetime"),
                    payload.get("description") or "",
                )
                open_google_calendar(payload, action.get("title", ""))
                self.drawer.set_status(f"CALENDAR // .ics 저장 및 Google Calendar 열기: {saved.name}")
            elif action_type == "email_draft":
                open_gmail_draft(payload, action.get("title", ""))
                self.drawer.set_status("GMAIL // 메일 초안 창을 열었습니다.")
        except Exception as exc:
            self.drawer.set_status(f"ERROR // 실행 오류: {exc}")

    def open_settings(self) -> None:
        dlg = SettingsDialog(self.config, self)
        if dlg.exec() == QDialog.Accepted:
            self.config.update(dlg.get_values())
            save_config(self.config)
            self.drawer.set_status(f"CONFIG // 판단 엔진 설정 저장 ({self.config['engine']})")

    def _on_audio_level(self, level: float) -> None:
        self.target_audio_level = level

    def _on_status_text(self, text: str) -> None:
        self.drawer.set_status(text, is_listening=self.recorder.is_recording)

    def _on_transcript_ready(self, text: str) -> None:
        self.drawer.input_box.setText(text)
        self.run_judgment(text)

    def _on_judgment_ready(self, result: dict[str, Any]) -> None:
        self.mode = "standby"
        self.drawer.show_judgment(result)
        self.drawer.set_status("READY // 판단 완료 — 아래 액션 카드에서 실행하세요")
        self._dock_drawer()
        if self.config.get("ttsEnabled", True):
            speak_text_async(result.get("reply_text", ""))

    def _on_error_text(self, msg: str) -> None:
        self.mode = "standby"
        self.drawer.set_status(f"NOTICE // {msg}", is_listening=False)

    def _on_recording_done(self) -> None:
        if self.mode == "listening":
            self.mode = "standby"
        self.drawer.set_status(self.drawer.status_label.text(), is_listening=False)

    def _tick_animation(self) -> None:
        speed = 2.8 if self.mode == "listening" else (3.6 if self.mode == "analyzing" else 1.0)
        self.angle_outer = (self.angle_outer + 0.55 * speed) % 360.0
        self.angle_mid = (self.angle_mid - 1.35 * speed) % 360.0
        self.angle_inner = (self.angle_inner + 2.2 * speed) % 360.0
        self.pulse_phase += 0.065 * speed
        self.audio_level += (self.target_audio_level - self.audio_level) * 0.25

        # Living movement on screen when not dragging and drawer is closed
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
                # Subtle organic hovering bob
                bob = math.sin(self.pulse_phase * 0.7) * 4.5
                self.move(self.x(), int(self._base_y + bob))

        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0

        if self.mode == "listening":
            primary = QColor(255, 59, 92)
            secondary = QColor(245, 158, 11)
            label_text = "LISTENING"
        elif self.mode == "analyzing":
            primary = QColor(245, 158, 11)
            secondary = QColor(0, 229, 255)
            label_text = "SCANNING"
        else:
            primary = QColor(0, 229, 255)
            secondary = QColor(56, 189, 248)
            label_text = "J.A.R.V.I.S."

        # Ambient radial glow
        glow = QRadialGradient(cx, cy, w * 0.48)
        glow.setColorAt(0.0, QColor(primary.red(), primary.green(), primary.blue(), 85))
        glow.setColorAt(0.55, QColor(primary.red(), primary.green(), primary.blue(), 26))
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(glow)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QRectF(4, 4, w - 8, h - 8))

        # 40-bar circular audio spectrum
        bars = 40
        base_r = 66.0
        for i in range(bars):
            ang = math.radians(i * (360.0 / bars) + self.angle_outer * 0.4)
            wave = (
                0.2 + 0.8 * abs(math.sin(self.pulse_phase * 1.8 + i * 0.45)) * max(0.35, self.audio_level)
                if self.mode != "standby"
                else 0.16 + 0.12 * abs(math.sin(self.pulse_phase + i * 0.3))
            )
            spike = 4.0 + wave * 18.0
            x1 = cx + math.cos(ang) * base_r
            y1 = cy + math.sin(ang) * base_r
            x2 = cx + math.cos(ang) * (base_r + spike)
            y2 = cy + math.sin(ang) * (base_r + spike)
            c = secondary if (i % 4 == 0) else primary
            pen = QPen(QColor(c.red(), c.green(), c.blue(), 195), 2.0)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.drawLine(int(x1), int(y1), int(x2), int(y2))

        # Outer dashed ring
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.angle_outer)
        outer_pen = QPen(QColor(primary.red(), primary.green(), primary.blue(), 130), 1.4, Qt.DashLine)
        painter.setPen(outer_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QRectF(-61, -61, 122, 122))
        painter.restore()

        # Middle counter-rotating arc segments
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.angle_mid)
        mid_pen = QPen(primary, 3.2)
        mid_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(mid_pen)
        painter.drawArc(QRectF(-50, -50, 100, 100), 15 * 16, 115 * 16)
        painter.drawArc(QRectF(-50, -50, 100, 100), 195 * 16, 115 * 16)
        painter.restore()

        # Inner high-speed ring
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self.angle_inner)
        inner_pen = QPen(QColor(secondary.red(), secondary.green(), secondary.blue(), 200), 1.8)
        painter.setPen(inner_pen)
        painter.drawArc(QRectF(-41, -41, 82, 82), 0, 140 * 16)
        painter.drawArc(QRectF(-41, -41, 82, 82), 180 * 16, 140 * 16)
        painter.restore()

        # Core dark glass sphere
        core_r = 35.0 + math.sin(self.pulse_phase) * 1.4 + self.audio_level * 4.0
        core_grad = QRadialGradient(cx, cy - 8, core_r * 1.2)
        core_grad.setColorAt(0.0, QColor(primary.red(), primary.green(), primary.blue(), 130))
        core_grad.setColorAt(0.55, QColor(6, 22, 46, 238))
        core_grad.setColorAt(1.0, QColor(3, 10, 24, 245))
        painter.setBrush(core_grad)
        painter.setPen(QPen(primary, 1.8))
        painter.drawEllipse(QRectF(cx - core_r, cy - core_r, core_r * 2, core_r * 2))

        # Core label
        painter.setPen(QColor("#e6f7ff"))
        font = QFont("Segoe UI", 8, QFont.Bold)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 1.1)
        painter.setFont(font)
        painter.drawText(QRectF(cx - 42, cy - 10, 84, 20), Qt.AlignCenter, label_text)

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
            "QMenu { background: #07162a; color: #e6f7ff; border: 1px solid #00e5ff; padding: 4px; }"
            "QMenu::item { padding: 6px 16px; }"
            "QMenu::item:selected { background: rgba(0, 229, 255, 65); }"
        )

        a_mic = menu.addAction("⏹ 음성 듣기 중지" if self.recorder.is_recording else "🎙️ 음성 명령 듣기")
        a_mic.triggered.connect(self.toggle_listening)

        a_hud = menu.addAction("📊 HUD 패널 접기" if self.drawer.isVisible() else "📊 HUD 패널 열기")
        a_hud.triggered.connect(self.toggle_drawer)

        a_roam = menu.addAction(
            "🛸 화면 자유 이동: 켜짐 (끄기)" if self.config.get("freeRoam") else "🛸 화면 자유 이동: 꺼짐 (켜기)"
        )
        a_roam.triggered.connect(self._toggle_roam)

        a_tts = menu.addAction(
            "🔊 음성 답변: 켜짐 (끄기)" if self.config.get("ttsEnabled", True) else "🔇 음성 답변: 꺼짐 (켜기)"
        )
        a_tts.triggered.connect(self._toggle_tts)

        a_cfg = menu.addAction("⚙️ 판단 엔진 설정")
        a_cfg.triggered.connect(self.open_settings)

        menu.addSeparator()
        a_quit = menu.addAction("❌ 종료")
        a_quit.triggered.connect(QApplication.instance().quit)

        menu.exec(global_pos)

    def _toggle_roam(self) -> None:
        self.config["freeRoam"] = not self.config.get("freeRoam", False)
        save_config(self.config)

    def _toggle_tts(self) -> None:
        self.config["ttsEnabled"] = not self.config.get("ttsEnabled", True)
        save_config(self.config)


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    overlay = JarvisOverlayApp()
    overlay.show()
    # Show the HUD drawer on first launch so the user sees controls right away
    overlay.toggle_drawer()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
