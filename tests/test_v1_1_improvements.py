"""v1.1.0: web_open intent, natural fallback reply, neural TTS pipeline (all offline / mocked)."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import native_voice  # noqa: E402
from backend.desktop_actions import (  # noqa: E402
    ALLOWED_SITES,
    DESKTOP_ACTION_TYPES,
    TimerManager,
    execute_desktop_action,
    normalize_site_key,
    open_allowed_site,
)
from backend.judgment_engine import (  # noqa: E402
    FALLBACK_REPLY,
    _build_llm_prompt,
    judge_locally,
)
from backend.native_voice import (  # noqa: E402
    DEFAULT_TTS_VOICE,
    TTS_TEMP_PREFIX,
    TTS_VOICES,
    cleanup_stale_tts_files,
    play_mp3_blocking,
    resolve_tts_voice,
    speak_text_async,
    speak_text_blocking,
    synthesize_neural_mp3,
)
from local_app import create_server  # noqa: E402


class TestWebOpenIntent(unittest.TestCase):
    def _single(self, text):
        res = judge_locally(text)
        self.assertEqual(len(res["actions"]), 1, res)
        return res, res["actions"][0]

    def test_site_open_commands(self):
        cases = {
            "유튜브 켜줘": "youtube",
            "유튜브 열어줘": "youtube",
            "유튜브 실행해줘": "youtube",
            "유튜브 띄워줘": "youtube",
            "네이버 켜줘": "naver",
            "깃허브 열어줘": "github",
            "구글 캘린더 열어줘": "calendar",
            "지메일 켜줘": "gmail",
            "노션 열어줘": "notion",
            "챗GPT 열어줘": "chatgpt",
            "구글 열어줘": "google",
            "크롬으로 유튜브 열어줘": "youtube",
        }
        for text, site in cases.items():
            with self.subTest(text=text):
                res, action = self._single(text)
                self.assertEqual(res["intent"], "web_open")
                self.assertEqual(action["type"], "web_open")
                self.assertEqual(action["payload"]["site"], site)
                self.assertEqual(action["payload"]["url"], ALLOWED_SITES[site][1])

    def test_reply_is_natural(self):
        res, _ = self._single("유튜브 켜줘")
        self.assertEqual(res["reply_text"], "네, 유튜브를 열어드릴게요.")
        res, _ = self._single("지메일 켜줘")
        self.assertEqual(res["reply_text"], "네, 지메일을 열어드릴게요.")
        res, _ = self._single("챗GPT 열어줘")
        self.assertEqual(res["reply_text"], "네, 챗GPT를 열어드릴게요.")

    def test_search_query_wins_over_site_open(self):
        for text, query in (
            ("유튜브에서 로파이 검색해줘", "로파이"),
            ("유튜브에서 로파이 틀어줘", "로파이"),
            ("유튜브에서 아이유 노래 검색해줘", "아이유 노래"),
            ("유튜브 열어서 아이유 노래 검색해줘", "아이유 노래"),
        ):
            with self.subTest(text=text):
                res, action = self._single(text)
                self.assertEqual(res["intent"], "web_search")
                self.assertEqual(action["payload"]["engine"], "youtube")
                self.assertEqual(action["payload"]["query"], query)

    def test_apps_and_other_intents_unchanged(self):
        self.assertEqual(judge_locally("크롬 켜줘")["intent"], "app_launch")
        self.assertEqual(judge_locally("구글 크롬 켜줘")["actions"][0]["payload"], {"app": "chrome"})
        self.assertEqual(judge_locally("메모장 열어줘")["intent"], "app_launch")
        self.assertEqual(judge_locally("10분 타이머 맞춰줘")["intent"], "timer")
        self.assertEqual(judge_locally("내일 오후 3시 깃허브 리뷰 회의 잡아줘")["intent"], "schedule")
        self.assertEqual(judge_locally("오늘 유튜브 프리미엄 1만원 결제")["intent"], "expense")

    def test_fallback_reply_is_friendly(self):
        res = judge_locally("오늘 날씨 어때")
        self.assertEqual(res["intent"], "question")
        self.assertEqual(res["reply_text"], FALLBACK_REPLY)
        self.assertTrue(res["reply_text"].startswith("죄송해요"))
        self.assertNotIn("일정 등록, 메모 정리, 메일 초안, 지출 기록", res["reply_text"])

    def test_llm_prompt_mentions_web_open(self):
        prompt = _build_llm_prompt("유튜브 켜줘")
        self.assertIn('"web_open"', prompt)
        self.assertIn("youtube|naver|google|gmail|calendar|github|notion|chatgpt", prompt)


class TestAllowedSites(unittest.TestCase):
    def test_allowlist_matches_plan(self):
        self.assertEqual(
            set(ALLOWED_SITES),
            {"youtube", "naver", "google", "gmail", "calendar", "github", "notion", "chatgpt"},
        )
        for _key, (_label, url) in ALLOWED_SITES.items():
            self.assertTrue(url.startswith("https://"))

    def test_normalize(self):
        self.assertEqual(normalize_site_key("YouTube"), "youtube")
        self.assertEqual(normalize_site_key("https://www.youtube.com/"), "youtube")
        for bad in (
            "https://evil.com",
            "https://www.youtube.com.evil.com",
            "https://evil.com/?u=https://www.youtube.com",
            "javascript:alert(1)",
            "file:///C:/Windows",
            "",
            None,
            123,
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(normalize_site_key(bad))

    def test_open_allowed_site(self):
        opened = []
        res = open_allowed_site("youtube", opened.append)
        self.assertTrue(res["ok"])
        self.assertEqual(opened, ["https://www.youtube.com"])
        res = open_allowed_site("https://evil.com", opened.append)
        self.assertFalse(res["ok"])
        self.assertEqual(len(opened), 1)

    def test_open_failure_is_reported(self):
        def boom(_url):
            raise OSError("no browser")

        res = open_allowed_site("naver", boom)
        self.assertFalse(res["ok"])
        self.assertIn("no browser", res["message"])

    def test_execute_desktop_action_web_open(self):
        self.assertIn("web_open", DESKTOP_ACTION_TYPES)
        timers = TimerManager()
        opened = []
        res = execute_desktop_action(
            {"type": "web_open", "payload": {"site": "github"}}, storage=None, timers=timers, open_url=opened.append
        )
        self.assertTrue(res["ok"])
        self.assertEqual(opened, ["https://github.com"])
        res = execute_desktop_action(
            {"type": "web_open", "payload": {"url": "https://evil.com"}}, storage=None, timers=timers, open_url=opened.append
        )
        self.assertFalse(res["ok"])
        self.assertEqual(len(opened), 1)


class TestWebOpenApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = create_server("127.0.0.1", 0, base_dir=Path(cls.tmp.name))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.timer_manager.cancel_all()
        cls.server.server_close()
        cls.tmp.cleanup()

    def _post(self, path, body):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_judge_returns_web_open(self):
        status, data = self._post("/api/judge", {"transcript": "유튜브 켜줘", "useContext": False})
        self.assertEqual(status, 200)
        self.assertEqual(data["intent"], "web_open")
        self.assertEqual(data["actions"][0]["payload"]["url"], "https://www.youtube.com")

    def test_execute_web_open(self):
        status, data = self._post("/api/execute", {"action": {"type": "web_open", "payload": {"site": "naver"}}})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["url"], "https://www.naver.com")

    def test_execute_web_open_rejects_unknown_site(self):
        status, data = self._post("/api/execute", {"action": {"type": "web_open", "payload": {"url": "https://evil.com"}}})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("허용되지 않은", data["error"])


class FakeCommunicate:
    instances = []
    fail = False
    write = b"ID3fake-mp3"

    def __init__(self, text, voice, rate="+0%"):
        self.text, self.voice, self.rate = text, voice, rate
        FakeCommunicate.instances.append(self)

    async def save(self, path):
        if FakeCommunicate.fail:
            raise ConnectionError("offline")
        Path(path).write_bytes(FakeCommunicate.write)


class FakeEdge:
    Communicate = FakeCommunicate


class TestNeuralTts(unittest.TestCase):
    def setUp(self):
        FakeCommunicate.instances = []
        FakeCommunicate.fail = False
        FakeCommunicate.write = b"ID3fake-mp3"

    def test_voice_presets(self):
        self.assertEqual(TTS_VOICES["sunhi"], "ko-KR-SunHiNeural")
        self.assertEqual(TTS_VOICES["injoon"], "ko-KR-InJoonNeural")
        self.assertIsNone(TTS_VOICES["system"])
        self.assertEqual(DEFAULT_TTS_VOICE, "sunhi")
        self.assertEqual(resolve_tts_voice("InJoon"), "injoon")
        self.assertEqual(resolve_tts_voice("ko-KR-InJoonNeural"), "injoon")
        self.assertEqual(resolve_tts_voice("system"), "system")
        for junk in (None, "", "ko-KR-Unknown", 3):
            self.assertEqual(resolve_tts_voice(junk), "sunhi")

    def test_synthesize_writes_temp_mp3(self):
        path = synthesize_neural_mp3("안녕하세요", "ko-KR-InJoonNeural", "+10%", edge_module=FakeEdge)
        try:
            self.assertIsNotNone(path)
            self.assertTrue(Path(path).name.startswith(TTS_TEMP_PREFIX))
            self.assertEqual(Path(path).read_bytes(), b"ID3fake-mp3")
            self.assertEqual(FakeCommunicate.instances[0].voice, "ko-KR-InJoonNeural")
            self.assertEqual(FakeCommunicate.instances[0].rate, "+10%")
        finally:
            if path:
                os.remove(path)

    def test_synthesize_failure_leaves_no_file(self):
        before = set(Path(tempfile.gettempdir()).glob(f"{TTS_TEMP_PREFIX}*.mp3"))
        FakeCommunicate.fail = True
        self.assertIsNone(synthesize_neural_mp3("안녕", "ko-KR-SunHiNeural", edge_module=FakeEdge))
        FakeCommunicate.fail = False
        FakeCommunicate.write = b""  # empty output counts as failure too
        self.assertIsNone(synthesize_neural_mp3("안녕", "ko-KR-SunHiNeural", edge_module=FakeEdge))
        after = set(Path(tempfile.gettempdir()).glob(f"{TTS_TEMP_PREFIX}*.mp3"))
        self.assertEqual(after - before, set())

    def test_bad_rate_is_sanitised(self):
        path = synthesize_neural_mp3("안녕", "ko-KR-SunHiNeural", "fast; rm -rf", edge_module=FakeEdge)
        os.remove(path)
        self.assertEqual(FakeCommunicate.instances[0].rate, "+0%")

    def test_missing_edge_tts_returns_none(self):
        class Broken:
            @property
            def Communicate(self):  # noqa: N802
                raise ImportError("edge_tts")

        self.assertIsNone(synthesize_neural_mp3("안녕", "ko-KR-SunHiNeural", edge_module=Broken()))

    def _speak(self, voice, synth_result=True, play_ok=True, system_raises=False):
        calls = []
        created = []

        def synth(text, voice_name, rate):
            calls.append(("synth", voice_name))
            if not synth_result:
                return None
            fd, path = tempfile.mkstemp(prefix=TTS_TEMP_PREFIX, suffix=".mp3")
            os.close(fd)
            created.append(path)
            return path

        def play(path):
            calls.append(("play", os.path.exists(path)))
            return play_ok

        def system(text):
            calls.append(("system", text))
            if system_raises:
                raise RuntimeError("no SAPI")

        used = speak_text_blocking(
            "네, 유튜브를 열어드릴게요.",
            voice,
            on_start=lambda: calls.append(("start",)),
            on_end=lambda: calls.append(("end",)),
            synthesize=synth,
            play=play,
            speak_system=system,
        )
        for path in created:
            self.assertFalse(os.path.exists(path), "temp mp3 must be deleted")
        return used, calls

    def test_neural_path(self):
        used, calls = self._speak("sunhi")
        self.assertEqual(used, "neural")
        self.assertEqual(calls, [("start",), ("synth", "ko-KR-SunHiNeural"), ("play", True), ("end",)])

    def test_injoon_voice(self):
        used, calls = self._speak("injoon")
        self.assertEqual(calls[1], ("synth", "ko-KR-InJoonNeural"))

    def test_fallback_when_synthesis_fails(self):
        used, calls = self._speak("sunhi", synth_result=False)
        self.assertEqual(used, "system")
        self.assertEqual([c[0] for c in calls], ["start", "synth", "system", "end"])

    def test_fallback_when_playback_fails(self):
        used, calls = self._speak("sunhi", play_ok=False)
        self.assertEqual(used, "system")
        self.assertEqual([c[0] for c in calls], ["start", "synth", "play", "system", "end"])

    def test_system_voice_skips_network(self):
        used, calls = self._speak("system")
        self.assertEqual(used, "system")
        self.assertEqual([c[0] for c in calls], ["start", "system", "end"])

    def test_on_end_runs_even_when_everything_fails(self):
        used, calls = self._speak("sunhi", synth_result=False, system_raises=True)
        self.assertEqual(used, "none")
        self.assertEqual(calls[-1], ("end",))
        self.assertEqual(calls[0], ("start",))

    def test_callback_errors_do_not_break_speech(self):
        def bad():
            raise RuntimeError("ui gone")

        used = speak_text_blocking(
            "안녕", "system", on_start=bad, on_end=bad, speak_system=lambda _t: None
        )
        self.assertEqual(used, "system")

    def test_empty_text_does_nothing(self):
        calls = []
        self.assertEqual(speak_text_blocking("   ", on_start=lambda: calls.append(1)), "none")
        self.assertIsNone(speak_text_async(""))
        self.assertEqual(calls, [])

    def test_async_falls_back_offline_and_calls_on_end(self):
        """Real speak_text_async with edge-tts unavailable and no system voice: on_end still fires."""
        done = threading.Event()
        original_synth = native_voice.synthesize_neural_mp3
        original_system = native_voice.speak_with_system_voice
        spoken = []
        try:
            native_voice.speak_text_blocking.__kwdefaults__["synthesize"] = lambda *a, **k: None
            native_voice.speak_text_blocking.__kwdefaults__["speak_system"] = spoken.append
            worker = speak_text_async("오프라인 테스트", "sunhi", on_end=done.set)
            worker.join(5)
        finally:
            native_voice.speak_text_blocking.__kwdefaults__["synthesize"] = original_synth
            native_voice.speak_text_blocking.__kwdefaults__["speak_system"] = original_system
        self.assertTrue(done.is_set())
        self.assertEqual(spoken, ["오프라인 테스트"])

    def test_mci_playback_sequence(self):
        commands = []

        def mci(cmd, buf, size, hwnd):
            commands.append(cmd.split()[0])
            return 0

        self.assertTrue(play_mp3_blocking("C:\\tmp\\a.mp3", platform_name="Windows", mci=mci))
        self.assertEqual(commands, ["open", "play", "close"])

    def test_mci_open_failure_falls_back(self):
        self.assertFalse(play_mp3_blocking("x.mp3", platform_name="Windows", mci=lambda *a: 263))

    def test_mci_play_failure_still_closes(self):
        commands = []

        def mci(cmd, *_):
            commands.append(cmd.split()[0])
            return 1 if cmd.startswith("play") else 0

        self.assertFalse(play_mp3_blocking("x.mp3", platform_name="Windows", mci=mci))
        self.assertEqual(commands, ["open", "play", "close"])

    def test_non_windows_linux_has_no_mp3_player(self):
        self.assertFalse(play_mp3_blocking("x.mp3", platform_name="Linux"))

    def test_cleanup_stale_files(self):
        fd, path = tempfile.mkstemp(prefix=TTS_TEMP_PREFIX, suffix=".mp3")
        os.close(fd)
        old = os.path.getmtime(path) - 3600
        os.utime(path, (old, old))
        fd2, fresh = tempfile.mkstemp(prefix=TTS_TEMP_PREFIX, suffix=".mp3")
        os.close(fd2)
        try:
            self.assertGreaterEqual(cleanup_stale_tts_files(max_age_seconds=600), 1)
            self.assertFalse(os.path.exists(path))
            self.assertTrue(os.path.exists(fresh))
        finally:
            for p in (path, fresh):
                if os.path.exists(p):
                    os.remove(p)


class TestBuildConfig(unittest.TestCase):
    def test_requirements_include_edge_tts(self):
        reqs = (ROOT / "requirements-build.txt").read_text(encoding="utf-8")
        self.assertIn("edge-tts>=6.1.12", reqs)

    def test_spec_bundles_edge_tts(self):
        spec = (ROOT / "voice_assistant.spec").read_text(encoding="utf-8")
        self.assertIn('collect_all("edge_tts")', spec)


if __name__ == "__main__":
    unittest.main()
