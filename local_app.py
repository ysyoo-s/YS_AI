"""Local desktop app launcher and API server for Voice AI Assistant.

Supports both source execution (`python3 local_app.py`) and PyInstaller
frozen Windows `.exe` execution (`VoiceAIAssistant.exe`).
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import secrets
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
from backend.personas import PERSONAS, get_persona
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

PERSONA_SETTING_KEY = "persona"
SESSION_COOKIE = "ys_session"
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_SECONDS = 60.0
# The asset folder is the repository itself when running from source, so only the web UI is
# served: never data/ (API keys, history), .git or the Python sources.
STATIC_FILES = ("/", "/index.html")
STATIC_DIRS = ("/src/", "/styles/")

LOGIN_PAGE = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>YS AI 로그인</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f17;color:#e2e8f0;font-family:system-ui,sans-serif}
form{display:grid;gap:12px;width:min(280px,80vw)}input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid #334155}
input{background:#111827;color:inherit}button{background:#0284c7;color:#fff;border:0}p{margin:0;color:#fca5a5;min-height:1.4em}
</style></head><body><form method="post" action="/login"><label for="token">접속 토큰(PIN)</label>
<input id="token" name="token" type="password" autocomplete="current-password" autofocus required>
<button>접속</button><p role="alert">%s</p></form></body></html>"""


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class TokenGuard:
    """Remote access check: a PIN typed once, then a random session cookie.

    Wrong PINs lock PIN entry for everyone for a minute (behind a tunnel every client has the
    same address, so per-IP counting would not work). Open sessions keep working meanwhile.
    """

    def __init__(self, token: str, clock: Any = time.monotonic):
        self._token = token.encode("utf-8")
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0
        self.session = secrets.token_urlsafe(32)

    def check_token(self, candidate: str) -> bool:
        with self._lock:
            if self._clock() < self._locked_until:
                return False
            if hmac.compare_digest(candidate.encode("utf-8", "replace"), self._token):
                self._failures = 0
                return True
            self._failures += 1
            if self._failures >= MAX_LOGIN_FAILURES:
                self._failures = 0
                self._locked_until = self._clock() + LOGIN_LOCK_SECONDS
                logger.warning("접속 토큰을 %d번 틀려 %d초 동안 잠급니다.", MAX_LOGIN_FAILURES, LOGIN_LOCK_SECONDS)
            return False

    def check_session(self, cookie_header: str) -> bool:
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE:
                return hmac.compare_digest(value.encode("utf-8", "replace"), self.session.encode("ascii"))
        return False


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

    def process(
        self, transcript: str, speech_started_ms_ago: float = 0.0, call_mode: bool = False
    ) -> dict[str, Any]:
        """Run one STT result through the state machine.

        ``call_mode`` comes with each request: the page owns the toggle, so a call on the
        phone never makes another open tab execute everything it overhears.

        ``speech_started_ms_ago`` lets the client say when the user *started* speaking,
        so STT latency does not eat the 4s command window after a bare wake word.
        """
        with self._lock:
            self._refresh()
            now = time.monotonic() - max(0.0, min(float(speech_started_ms_ago), 30000.0)) / 1000.0
            self._machine.call_mode = call_mode
            result = self._machine.on_transcript(transcript, now=now)
            self._machine.call_mode = False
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
    token: str = "",
):
    guard = TokenGuard(token) if token else None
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

        def _send_login(self, status: int, message: str = "") -> None:
            encoded = (LOGIN_PAGE.replace("%s", message)).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(encoded)

        def _authorized(self) -> bool:
            """Gate for every request except /api/health and /login. Answers the refusal itself."""
            if guard is None:
                # No token: this PC only. A foreign Host header means a tunnel or DNS rebinding.
                host = urllib.parse.urlsplit("//" + self.headers.get("Host", "127.0.0.1")).hostname or ""
                if is_loopback_host(host):
                    return True
                self._drain_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "원격 접속은 --token 옵션이 필요합니다."})
                return False
            if guard.check_session(self.headers.get("Cookie", "")):
                return True
            candidate = self.headers.get("X-YS-Token")
            if candidate is not None and guard.check_token(candidate):
                return True
            self._drain_body()
            if self.path.startswith("/api/"):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "접속 토큰이 필요합니다."})
            else:
                self._send_login(HTTPStatus.UNAUTHORIZED)
            return False

        def _drain_body(self) -> bytes:
            """Read a small body before refusing: closing with unread data resets the connection."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return b""
            return self.rfile.read(min(length, 65536)) if length > 0 else b""

        def _handle_login(self) -> None:
            form = urllib.parse.parse_qs(self._drain_body().decode("utf-8", "replace"))
            if guard is not None and not guard.check_token((form.get("token") or [""])[0]):
                self._send_login(HTTPStatus.UNAUTHORIZED, "토큰이 맞지 않거나 잠시 잠겼습니다. 1분 뒤 다시 시도해 주세요.")
                return
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            if guard is not None:
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                self.send_header(
                    "Set-Cookie", f"{SESSION_COOKIE}={guard.session}; Path=/; HttpOnly; SameSite=Lax{secure}"
                )
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _is_static(self) -> bool:
            # Same decoding as SimpleHTTPRequestHandler; any ".." or backslash is refused outright.
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            if ".." in path or "\\" in path:
                return False
            return path in STATIC_FILES or path.startswith(STATIC_DIRS)

        def do_HEAD(self) -> None:
            if not self._authorized():
                return
            if self._is_static():
                super().do_HEAD()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/health" and guard is not None and not guard.check_session(
                self.headers.get("Cookie", "")
            ):
                self._send_json(HTTPStatus.OK, {"ok": True, "version": APP_VERSION})  # public: no local paths
                return
            if not self._authorized():
                return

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

            if parsed.path == "/api/persona":
                self._send_json(HTTPStatus.OK, self._persona_payload())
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

            if self._is_static():
                super().do_GET()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        @staticmethod
        def _persona_payload() -> dict[str, Any]:
            return {
                "current": get_persona(storage.get_setting(PERSONA_SETTING_KEY)),
                "personas": [get_persona(key) for key in PERSONAS],
            }

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/login":
                self._handle_login()
                return
            if not self._authorized():
                return

            if parsed.path == "/api/persona":
                try:
                    body = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    body = None
                persona = body.get("persona") if isinstance(body, dict) else None
                if not isinstance(persona, str) or persona not in PERSONAS:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": f"persona는 {', '.join(PERSONAS)} 중 하나여야 합니다."}
                    )
                    return
                storage.set_setting(PERSONA_SETTING_KEY, persona)
                self._send_json(HTTPStatus.OK, self._persona_payload())
                return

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
                        persona=storage.get_setting(PERSONA_SETTING_KEY),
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
                self._send_json(HTTPStatus.OK, wake_service.process(transcript, ago, body.get("callMode") is True))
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
            if not self._authorized():
                return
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
    token: str = "",
) -> ThreadingHTTPServer:
    if not token and not is_loopback_host(host):
        raise ValueError("외부에서 접속할 수 있는 주소로 열려면 접속 토큰이 필요합니다.")
    resolved_data_root = base_dir or DATA_ROOT_DIR
    resolved_asset_dir = asset_dir or ASSET_DIR
    storage = LocalStorage(resolved_data_root)
    timer_manager = TimerManager()
    handler_cls = make_handler(storage, asset_dir=resolved_asset_dir, timer_manager=timer_manager, token=token)
    bind_port = find_available_port(host, port)
    server = ThreadingHTTPServer((host, bind_port), handler_cls)
    server.timer_manager = timer_manager  # type: ignore[attr-defined]  # cancel_all() on shutdown
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Voice AI Assistant Local Desktop App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--token", default="", help="Access token (PIN) for remote use; random when --host is not local")
    parser.add_argument("--port", type=int, default=4173, help="Bind port (default: 4173)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--browser", action="store_true", help="Force browser mode instead of native desktop window")
    parser.add_argument("--window", action="store_true", help="Open inside a native desktop window (requires pywebview)")
    args = parser.parse_args()

    setup_app_logger(DATA_ROOT_DIR / "data")
    token = args.token.strip()
    generated = not token and not is_loopback_host(args.host)
    if generated:
        token = f"{secrets.randbelow(10**6):06d}"
    server = create_server(args.host, args.port, token=token)
    actual_port = server.server_address[1]
    local_host = "127.0.0.1" if args.host in ("", "0.0.0.0") else args.host
    url = f"http://{local_host}:{actual_port}"
    logger.info("로컬 앱 v%s 시작: %s", APP_VERSION, url)

    # Frozen Windows .exe defaults to native desktop window when pywebview is bundled, unless --browser is passed.
    prefer_window = args.window or (getattr(sys, "frozen", False) and not args.browser and not args.no_browser)

    print(f"Voice AI Assistant 로컬 앱 실행 중: {url}")
    if token:
        # Printed only, never logged.
        print(f"접속 토큰(PIN): {token}" if generated else "접속 토큰이 설정되어 있습니다.")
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
