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
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.judgment_engine import is_ollama_available, judge_utterance
from backend.storage import LocalStorage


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


def make_handler(storage: LocalStorage, asset_dir: Path = ASSET_DIR):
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

            super().do_GET()

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)

            if parsed.path == "/api/judge":
                try:
                    body = self._read_json_body()
                    result = judge_utterance(
                        body.get("transcript", ""),
                        engine=body.get("engine", "auto"),
                        gemini_api_key=body.get("geminiApiKey", ""),
                        ollama_model=body.get("ollamaModel", "gemma3"),
                    )
                    storage.save_judgment(result)
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if parsed.path == "/api/execute":
                try:
                    body = self._read_json_body()
                    action = body.get("action") or {}
                    action_type = action.get("type")
                    payload = action.get("payload") or {}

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
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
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
    handler_cls = make_handler(storage, asset_dir=resolved_asset_dir)
    bind_port = find_available_port(host, port)
    return ThreadingHTTPServer((host, bind_port), handler_cls)


def main() -> None:
    parser = argparse.ArgumentParser(description="Voice AI Assistant Local Desktop App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=4173, help="Bind port (default: 4173)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--browser", action="store_true", help="Force browser mode instead of native desktop window")
    parser.add_argument("--window", action="store_true", help="Open inside a native desktop window (requires pywebview)")
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}"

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
            server.server_close()
            return
        except Exception as exc:
            print(f"네이티브 창 모드를 열 수 없어 기본 브라우저로 실행합니다: {exc}")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n로컬 앱을 종료합니다.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
