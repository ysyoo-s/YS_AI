"""Local desktop app launcher and API server for Voice AI Assistant.

Supports both source execution (`python3 local_app.py`) and PyInstaller
frozen Windows `.exe` execution (`VoiceAIAssistant.exe`).
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.hud_config import get_system_stats, load_hud_config, validate_hud_config
from backend.judgment_engine import is_ollama_available, judge_utterance
from backend.storage import LocalStorage
from backend.app_logging import get_logger, setup_app_logger
from backend.desktop_actions import (
    DESKTOP_ACTION_TYPES,
    TimerManager,
    execute_desktop_action,
    timer_done_message,
)
from backend.wake_word import (
    AssistantState,
    build_wake_machine,
    default_wake_settings,
    WAKE_WORD_SETTING_KEY,
    is_openwakeword_available,
    load_shared_wake_settings,
    normalize_wake_settings,
    resolve_wake_engine,
)

APP_VERSION = "1.0.0"
logger = get_logger("ys_ai.local_app")


def read_legacy_overlay_config(storage: LocalStorage) -> dict[str, Any]:
    """The overlay's data/config.json (if any), used only for the one-time migration."""
    path = storage.data_dir / "config.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


class WakeWordService:
    """Thread-safe owner of one WakeWordStateMachine per server instance.

    Settings live in SQLite (settings["wake_word"]), shared with the desktop overlay;
    changes the overlay makes are picked up on the next snapshot/process call.
    """

    def __init__(self, storage: LocalStorage):
        self._storage = storage
        self._lock = threading.Lock()
        self._settings = load_shared_wake_settings(storage, read_legacy_overlay_config(storage))
        self._machine = self._build_machine(self._settings)

    def _refresh(self) -> None:
        """Adopt settings changed by another process (the overlay). Caller holds the lock."""
        saved = self._storage.get_setting(WAKE_WORD_SETTING_KEY)
        if not isinstance(saved, dict) or saved == self._settings:
            return
        settings, _ = normalize_wake_settings(saved)
        if settings is not None and settings != self._settings:
            self._settings = settings
            self._machine = self._build_machine(settings)

    def _public(self) -> dict[str, Any]:
        # The web page itself always detects via browser STT transcripts; "activeEngine"
        # reports what the requested engine resolves to on this machine (desktop overlay).
        return {
            **self._settings,
            "state": self._machine.state.value,
            "openWakeWordAvailable": is_openwakeword_available(),
            "activeEngine": resolve_wake_engine(self._settings),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            self._machine.check_timeout()
            return self._public()

    def update(self, payload: Any) -> tuple[dict[str, Any] | None, str]:
        with self._lock:
            self._refresh()
            settings, error = normalize_wake_settings(payload, base=self._settings)
            if settings is None:
                return None, error
            self._storage.set_setting(WAKE_WORD_SETTING_KEY, settings)
            self._settings = settings
            self._machine = self._build_machine(settings)
            return self._public(), ""

    @staticmethod
    def _build_machine(settings: dict[str, Any]):
        # The HTTP API only ever receives transcripts, so it always matches text.
        return build_wake_machine({**settings, "engine": "transcript"})

    def process(self, transcript: str, speech_started_ms_ago: float = 0.0) -> dict[str, Any]:
        """Run one STT result through the state machine.

        ``speech_started_ms_ago`` lets the client say when the user *started* speaking,
        so STT latency does not eat the 4s command window after a bare wake word.
        """
        with self._lock:
            self._refresh()
            now = time.monotonic() - max(0.0, min(float(speech_started_ms_ago), 30000.0)) / 1000.0
            result = self._machine.on_transcript(transcript, now=now)
            if result.get("action") == "execute_command":
                # The client runs /api/judge itself, so the server-side machine goes
                # straight back to IDLE; TTS echo is guarded via /api/wake-word/tts.
                self._machine.finish_processing(has_tts=False)
                result["state"] = self._machine.state.value
            return result

    def tts_event(self, event: str) -> dict[str, Any] | None:
        with self._lock:
            if event == "start":
                self._machine.on_tts_start()
            elif event == "end":
                if self._machine.state == AssistantState.SPEAKING:
                    self._machine.on_tts_end()
            else:
                return None
            return {"ok": True, "state": self._machine.state.value}


def get_runtime_paths() -> tuple[Path, Path]:
    """Return (asset_dir, data_root_dir) for both normal Python and PyInstaller .exe."""
    if getattr(sys, "frozen", False):
        asset_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        data_root_dir = Path(sys.executable).resolve().parent
    else:
        asset_dir = Path(__file__).resolve().parent
        data_root_dir = asset_dir
    return asset_dir, data_root_dir


ASSET_DIR, DATA_ROOT_DIR = get_runtime_paths()


def find_available_port(host: str, preferred_port: int) -> int:
    """Return preferred_port if free, otherwise let OS pick an available ephemeral port."""
    if preferred_port == 0:
        return 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, preferred_port))
            return preferred_port
        except OSError:
            return 0


def make_handler(
    storage: LocalStorage,
    asset_dir: Path = ASSET_DIR,
    timer_manager: TimerManager | None = None,
):
    wake_service = WakeWordService(storage)
    timer_manager = timer_manager or TimerManager()

    class AssistantRequestHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, directory=str(asset_dir), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "version": APP_VERSION,
                        "mode": "local-exe" if getattr(sys, "frozen", False) else "local-app",
                        "python": sys.version.split()[0],
                        "ollamaAvailable": is_ollama_available(),
                        "dataDir": str(storage.data_dir),
                    },
                )
                return

            if parsed.path == "/api/history":
                self._send_json(HTTPStatus.OK, {"items": storage.list_history(limit=30)})
                return

            if parsed.path == "/api/wake-word/config":
                self._send_json(HTTPStatus.OK, wake_service.snapshot())
                return

            if parsed.path == "/api/hud/config":
                self._send_json(HTTPStatus.OK, load_hud_config(storage.get_hud_profile()))
                return

            if parsed.path == "/api/system/stats":
                self._send_json(HTTPStatus.OK, get_system_stats())
                return

            if parsed.path == "/api/timers":
                query = urllib.parse.parse_qs(parsed.query)
                try:
                    since = float((query.get("since") or ["0"])[0])
                except ValueError:
                    since = 0.0
                fired = timer_manager.list_fired(since)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "active": timer_manager.list_active(),
                        "fired": [{**item, "message": timer_done_message(item)} for item in fired],
                        "now": time.time(),
                    },
                )
                return

            super().do_GET()

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)

            if parsed.path.startswith("/api/wake-word/"):
                self._handle_wake_word_post(parsed.path)
                return

            if parsed.path == "/api/hud/config":
                try:
                    config = validate_hud_config(self._read_json_body())
                except (ValueError, UnicodeDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                storage.save_hud_profile(config)
                self._send_json(HTTPStatus.OK, config)
                return

            if parsed.path == "/api/judge":
                try:
                    body = self._read_json_body()
                    # Multi-turn: the last 4 saved turns are passed as context unless the
                    # client explicitly asks for a one-shot judgment ("useContext": false).
                    use_context = body.get("useContext", True) is not False
                    result = judge_utterance(
                        body.get("transcript", ""),
                        engine=body.get("engine", "auto"),
                        gemini_api_key=body.get("geminiApiKey", ""),
                        ollama_model=body.get("ollamaModel", "gemma3"),
                        context=storage.get_recent_context(limit=4) if use_context else None,
                    )
                    storage.save_judgment(result)
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    # Only the error is logged: never the request body (it may carry API keys).
                    logger.exception("/api/judge 처리 중 오류")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if parsed.path == "/api/execute":
                body: Any = {}
                try:
                    body = self._read_json_body()
                    action = body.get("action") or {}
                    action_type = action.get("type")
                    payload = action.get("payload") or {}

                    if action_type in DESKTOP_ACTION_TYPES:
                        # The browser opens search / web_open tabs itself (open_url=None), so the
                        # server only validates them against the allowlist; timers run here
                        # and completions are exposed via GET /api/timers for the page to poll.
                        result = execute_desktop_action(action, storage=storage, timers=timer_manager)
                        self._send_json(
                            HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST,
                            result if result.get("ok") else {**result, "error": result.get("message")},
                        )
                        return

                    if action_type == "doc_create":
                        saved = storage.save_markdown_note(
                            payload.get("title") or action.get("title") or "음성 메모",
                            payload.get("content") or "",
                            payload.get("createdAt"),
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "savedPath": str(saved),
                                "message": f"로컬 마크다운 파일로 저장했습니다: {saved.name}",
                            },
                        )
                        return

                    if action_type == "sheet_append":
                        saved = storage.append_expense_csv(
                            payload.get("date") or "",
                            payload.get("category") or "일반",
                            payload.get("amount") or 0,
                            payload.get("memo") or "",
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "savedPath": str(saved),
                                "message": f"로컬 CSV 시트에 행을 추가했습니다: {saved.name}",
                            },
                        )
                        return

                    if action_type == "calendar_create":
                        saved = storage.save_ics_event(
                            payload.get("title") or action.get("title") or "새 일정",
                            payload.get("datetime"),
                            payload.get("description") or "",
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "savedPath": str(saved),
                                "message": f"로컬 .ics 일정 파일을 저장하고 Google Calendar도 열었습니다: {saved.name}",
                            },
                        )
                        return

                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": "작업을 처리했습니다."},
                    )
                except Exception as exc:
                    action_type = (body.get("action") or {}).get("type") if isinstance(body, dict) else None
                    logger.exception("/api/execute 처리 중 오류 (type=%s)", action_type)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

        def _handle_wake_word_post(self, path: str) -> None:
            try:
                body = self._read_json_body()
            except (ValueError, UnicodeDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON 본문을 읽을 수 없습니다."})
                return
            if not isinstance(body, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON 객체가 필요합니다."})
                return

            if path == "/api/wake-word/config":
                saved, error = wake_service.update(body)
                if saved is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": error})
                    return
                self._send_json(HTTPStatus.OK, saved)
                return

            if path == "/api/wake-word/process":
                transcript = body.get("transcript", "")
                if not isinstance(transcript, str):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "transcript는 문자열이어야 합니다."})
                    return
                ago = body.get("speechStartedMsAgo", 0)
                if isinstance(ago, bool) or not isinstance(ago, (int, float)) or ago < 0:
                    ago = 0
                self._send_json(HTTPStatus.OK, wake_service.process(transcript, ago))
                return

            if path == "/api/wake-word/tts":
                result = wake_service.tts_event(body.get("event", ""))
                if result is None:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "event는 'start' 또는 'end'여야 합니다."})
                    return
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/history":
                storage.clear_history()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

    return AssistantRequestHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 4173,
    base_dir: Path | None = None,
    asset_dir: Path | None = None,
) -> ThreadingHTTPServer:
    resolved_data_root = base_dir or DATA_ROOT_DIR
    resolved_asset_dir = asset_dir or ASSET_DIR
    storage = LocalStorage(resolved_data_root)
    timer_manager = TimerManager()
    handler_cls = make_handler(storage, asset_dir=resolved_asset_dir, timer_manager=timer_manager)
    bind_port = find_available_port(host, port)
    server = ThreadingHTTPServer((host, bind_port), handler_cls)
    server.timer_manager = timer_manager  # type: ignore[attr-defined]  # cancel_all() on shutdown
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Voice AI Assistant Local Desktop App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=4173, help="Bind port (default: 4173)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--browser", action="store_true", help="Force browser mode instead of native desktop window")
    parser.add_argument("--window", action="store_true", help="Open inside a native desktop window (requires pywebview)")
    args = parser.parse_args()

    setup_app_logger(DATA_ROOT_DIR / "data")
    server = create_server(args.host, args.port)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}"
    logger.info("로컬 앱 v%s 시작: %s", APP_VERSION, url)

    # Frozen Windows .exe defaults to native desktop window when pywebview is bundled, unless --browser is passed.
    prefer_window = args.window or (getattr(sys, "frozen", False) and not args.browser and not args.no_browser)

    print(f"Voice AI Assistant 로컬 앱 실행 중: {url}")
    print(f"로컬 데이터 저장 경로: {DATA_ROOT_DIR / 'data'}")

    if prefer_window:
        try:
            import webview  # type: ignore

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            webview.create_window(
                "음성 내용 판단 AI 비서",
                url,
                width=1140,
                height=800,
                min_size=(840, 620),
            )
            webview.start()
            server.shutdown()
            server.timer_manager.cancel_all()
            server.server_close()
            return
        except Exception as exc:
            logger.warning("네이티브 창 모드 실패, 브라우저로 전환: %s", exc)
            print(f"네이티브 창 모드를 열 수 없어 기본 브라우저로 실행합니다: {exc}")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n로컬 앱을 종료합니다.")
    finally:
        server.timer_manager.cancel_all()
        server.server_close()


if __name__ == "__main__":
    main()
