"""Local desktop app launcher and API server for Voice AI Assistant.

Run:
    python3 local_app.py
    python3 local_app.py --window   # Opens in a native desktop window if pywebview is installed
"""

from __future__ import annotations

import argparse
import json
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

BASE_DIR = Path(__file__).resolve().parent


def make_handler(storage: LocalStorage):
    class AssistantRequestHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, directory=str(BASE_DIR), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            # Keep local console clean while still showing startup info.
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
                        "mode": "local-app",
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


def create_server(host: str = "127.0.0.1", port: int = 4173, base_dir: Path = BASE_DIR) -> ThreadingHTTPServer:
    storage = LocalStorage(base_dir)
    handler_cls = make_handler(storage)
    return ThreadingHTTPServer((host, port), handler_cls)


def main() -> None:
    parser = argparse.ArgumentParser(description="Voice AI Assistant Local Desktop App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=4173, help="Bind port (default: 4173)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--window", action="store_true", help="Open inside a native desktop window (requires pywebview)")
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"Voice AI Assistant 로컬 앱 실행 중: {url}")
    print(f"로컬 데이터 저장 경로: {BASE_DIR / 'data'}")
    print("종료하려면 Ctrl+C를 누르세요.")

    if args.window:
        try:
            import webview  # type: ignore

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            webview.create_window("음성 내용 판단 AI 비서", url, width=1120, height=780)
            webview.start()
            server.shutdown()
            return
        except ImportError:
            print("pywebview가 설치되어 있지 않아 기본 브라우저 모드로 실행합니다. (pip install pywebview)")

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
