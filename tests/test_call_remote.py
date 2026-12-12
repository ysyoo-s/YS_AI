"""Continuous call mode, remote access token and Qwen3-TTS fallback
(plan: ys_ai_openjavis_unified_plan.md, PR 2). No audio, no outside network."""

import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import local_app  # noqa: E402
from backend import native_voice  # noqa: E402
from backend.wake_word import AssistantState, build_wake_machine, is_call_end_phrase  # noqa: E402


class CallModeTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.sm = build_wake_machine({"enabled": False}, clock=lambda: self.now)
        self.sm.call_mode = True

    def say(self, text):
        self.now += 1.0
        return self.sm.on_transcript(text)

    def test_listens_again_after_each_reply_without_wake_word(self):
        for text in ("오늘 지출 얼마야", "그럼 어제는"):
            self.assertEqual(self.say(text)["command"], text)
            self.sm.on_tts_start()
            self.assertEqual(self.say("스피커 소리")["reason"], "speaking_echo_guard")
            self.sm.on_tts_end()
            self.assertEqual(self.sm.state, AssistantState.IDLE)

    def test_wake_word_is_still_stripped(self):
        self.assertEqual(self.say("자비스 볼륨 올려줘")["command"], "볼륨 올려줘")

    def test_end_phrase_closes_the_call(self):
        self.assertEqual(self.say("대화 끝")["action"], "call_ended")
        self.assertFalse(self.sm.call_mode)
        self.assertEqual(self.say("볼륨 올려줘")["reason"], "disabled")

    def test_end_phrase_after_bare_wake_word(self):
        self.sm.set_enabled(True)
        self.assertEqual(self.say("자비스")["action"], "prompt_command")
        self.assertEqual(self.say("통화 종료해줘")["action"], "call_ended")

    def test_end_phrase_matching(self):
        for text in ("대화 끝", "통화 종료", "통화 종료해줘.", "이제 대화 끝낼게", "자비스, 대화 종료"):
            self.assertTrue(is_call_end_phrase(text, ("자비스",)), text)
        for text in ("통화 종료 버튼 눌러줘", "대화 끝나면 알려줘", "영상 통화 종료 시간 적어줘", "끝", ""):
            self.assertFalse(is_call_end_phrase(text, ("자비스",)), text)

    def test_off_by_default(self):
        machine = build_wake_machine({"enabled": True}, clock=lambda: self.now)
        self.assertEqual(machine.on_transcript("볼륨 올려줘")["reason"], "no_wake_word")


class ServerCase(unittest.TestCase):
    token = ""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.server = local_app.create_server("127.0.0.1", 0, base_dir=self.base, token=self.token)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            if isinstance(body, dict):
                body = json.dumps(body).encode("utf-8")
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace"), resp.headers
        finally:
            conn.close()


class TokenTests(ServerCase):
    token = "비밀-1234"

    def login(self, token):
        return self.request("POST", "/login", urllib.parse.urlencode({"token": token}).encode("ascii"))

    def test_api_needs_token(self):
        for method, path in (
            ("GET", "/api/history"), ("GET", "/api/persona"), ("DELETE", "/api/history"),
            ("POST", "/api/judge"), ("POST", "/api/execute"), ("POST", "/api/wake-word/process"),
        ):
            self.assertEqual(self.request(method, path, {"x": 1})[0], 401, path)
            self.assertEqual(self.request(method, path, {"x": 1}, {"X-YS-Token": "wrong"})[0], 401, path)

    def test_health_is_public_but_shows_no_paths(self):
        status, body, _ = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(set(json.loads(body)), {"ok", "version"})

    def test_page_shows_login_and_head_is_guarded(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 401)
        self.assertIn('action="/login"', body)
        self.assertEqual(self.request("HEAD", "/index.html")[0], 401)

    def test_login_cookie_opens_everything(self):
        self.assertEqual(self.login("nope")[0], 401)
        status, _, headers = self.login(self.token)
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("1234", cookie)  # a session id, never the PIN
        auth = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self.request("GET", "/api/history", headers=auth)[0], 200)
        self.assertEqual(self.request("GET", "/", headers=auth)[0], 200)
        self.assertIn("dataDir", self.request("GET", "/api/health", headers=auth)[1])


class HeaderTokenTests(ServerCase):
    token = "482913"

    def test_header(self):
        self.assertEqual(self.request("GET", "/api/history", headers={"X-YS-Token": self.token})[0], 200)

    def test_lockout_blocks_guessing_but_not_open_sessions(self):
        now = [0.0]
        guard = local_app.TokenGuard(self.token, clock=lambda: now[0])
        for _ in range(local_app.MAX_LOGIN_FAILURES):
            self.assertFalse(guard.check_token("000000"))
        self.assertFalse(guard.check_token(self.token))
        self.assertTrue(guard.check_session(f"a=b; {local_app.SESSION_COOKIE}={guard.session}"))
        now[0] += local_app.LOGIN_LOCK_SECONDS
        self.assertTrue(guard.check_token(self.token))


class LocalServerTests(ServerCase):
    def test_only_web_ui_files_are_served(self):
        for path in ("/", "/index.html", "/src/app.js", "/styles/main.css"):
            self.assertEqual(self.request("GET", path)[0], 200, path)
        for path in ("/local_app.py", "/README.md", "/data/config.json", "/.git/config", "//local_app.py",
                     "/src/../local_app.py", "/src/%2e%2e/local_app.py", "/src/..%5clocal_app.py", "/backend/"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_tunnel_without_token_is_refused(self):
        for path in ("/", "/api/history", "/api/health"):
            self.assertEqual(self.request("GET", path, headers={"Host": "my-pc.example.ts.net"})[0], 403, path)
        self.assertEqual(self.request("GET", "/api/history", headers={"Host": "localhost:4173"})[0], 200)

    def test_public_bind_requires_token(self):
        for host in ("0.0.0.0", "", "192.168.0.5"):
            with self.assertRaises(ValueError):
                local_app.create_server(host, 0, base_dir=self.base)

    def test_main_prints_random_pin_for_public_host(self):
        server = mock.Mock(server_address=("0.0.0.0", 4173))
        server.serve_forever.side_effect = KeyboardInterrupt
        with mock.patch.object(local_app, "create_server", return_value=server) as create, \
                mock.patch.object(local_app, "setup_app_logger"), \
                mock.patch.object(sys, "argv", ["local_app.py", "--host", "0.0.0.0", "--no-browser"]), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            local_app.main()
        pin = create.call_args.kwargs["token"]
        self.assertRegex(pin, r"^\d{6}$")
        self.assertIn(pin, out.getvalue())

    def test_call_mode_is_per_request(self):
        def process(text, **extra):
            return json.loads(self.request("POST", "/api/wake-word/process", {"transcript": text, **extra})[1])

        self.assertEqual(process("볼륨 올려줘", callMode=True)["action"], "execute_command")
        self.assertEqual(process("볼륨 올려줘")["reason"], "disabled")  # another tab is unaffected
        self.assertEqual(process("대화 끝", callMode=True)["action"], "call_ended")

    def test_persona_is_saved_and_used(self):
        self.assertEqual(json.loads(self.request("GET", "/api/persona")[1])["current"]["id"], "jarvis")
        for bad in ({"persona": "hal"}, {"persona": ["friday"]}, {}):
            self.assertEqual(self.request("POST", "/api/persona", bad)[0], 400)
        self.assertEqual(self.request("POST", "/api/persona", {"persona": "friday"})[0], 200)
        self.assertEqual(json.loads(self.request("GET", "/api/persona")[1])["current"]["id"], "friday")
        with mock.patch.object(local_app, "judge_utterance", side_effect=ValueError("stop")) as judge:
            self.request("POST", "/api/judge", {"transcript": "안녕"})
        self.assertEqual(judge.call_args.kwargs["persona"], "friday")


class Qwen3Tests(unittest.TestCase):
    def setUp(self):
        self.reset()
        self.addCleanup(self.reset)

    def reset(self):
        native_voice._qwen3_retry_at = 0.0
        native_voice._stop_event.clear()

    def speak(self, **kw):
        kw = {"synthesize_qwen3": lambda *a: None, "synthesize": lambda *a: None, "play": lambda p: True,
              "speak_system": lambda t: None, **kw}
        return native_voice.speak_text_blocking("안녕하세요", "qwen3", **kw)

    def test_request_and_wav_file(self):
        urlopen = mock.Mock(return_value=io.BytesIO(b"RIFF....WAVE"))
        path = native_voice.synthesize_qwen3_wav("안녕", "http://127.0.0.1:9/tts", urlopen=urlopen)
        self.addCleanup(os.remove, path)
        self.assertTrue(path.endswith(".wav"))
        self.assertEqual(Path(path).read_bytes(), b"RIFF....WAVE")
        req = urlopen.call_args.args[0]
        self.assertEqual(json.loads(req.data), {"text": "안녕", "lang": "ko"})

    def test_bad_answers_return_none_and_pause_retries(self):
        urlopen = mock.Mock(return_value=io.BytesIO(b'{"error": "no model"}'))
        self.assertIsNone(native_voice.synthesize_qwen3_wav("안녕", urlopen=urlopen))
        self.assertIsNone(native_voice.synthesize_qwen3_wav("안녕", urlopen=urlopen))
        urlopen.assert_called_once()
        self.reset()
        self.assertIsNone(native_voice.synthesize_qwen3_wav("안녕", "file:///C:/secret.wav", urlopen=urlopen))
        urlopen.assert_called_once()

    def test_fallback_chain(self):
        self.assertEqual(self.speak(synthesize_qwen3=lambda *a: "q.wav"), "qwen3")
        edge = mock.Mock(return_value="e.mp3")
        self.assertEqual(self.speak(synthesize=edge), "neural")
        self.assertEqual(edge.call_args.args[1], "ko-KR-SunHiNeural")
        self.assertEqual(self.speak(), "system")

    def test_stop_does_not_fall_back(self):
        edge = mock.Mock()

        def stopped(_path):
            native_voice.stop_speaking()
            return False

        self.assertEqual(self.speak(synthesize_qwen3=lambda *a: "q.wav", play=stopped, synthesize=edge), "stopped")
        edge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
