import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from backend.judgment_engine import judge_locally, parse_korean_amount, parse_korean_datetime
from backend.native_voice import compute_pcm_rms, normalize_and_trim_pcm, pcm_to_wav_bytes
from local_app import create_server


class TestPythonJudgmentEngine(unittest.TestCase):
    def test_compute_pcm_rms(self):
        self.assertEqual(compute_pcm_rms(b""), 0.0)
        self.assertGreater(compute_pcm_rms(b"\x00\x40" * 16), 0.4)

    def test_audio_normalization_and_wav(self):
        quiet = [0.0] * 800 + [0.02, -0.02] * 400 + [0.0] * 800
        pcm = normalize_and_trim_pcm(quiet, 16000, noise_floor=0.003)
        self.assertGreater(compute_pcm_rms(pcm), 0.15)
        wav = pcm_to_wav_bytes(pcm, 16000)
        self.assertTrue(wav.startswith(b"RIFF"))

    def test_parse_korean_datetime(self):
        base = datetime(2026, 12, 10, 9, 0, 0)
        parsed = parse_korean_datetime("내일 오후 3시 반에 팀 미팅", base)
        self.assertTrue(parsed["matched"])
        self.assertEqual(parsed["isoLocal"], "2026-12-11T15:30:00")

    def test_parse_korean_amount(self):
        self.assertEqual(parse_korean_amount("점심 1만 5천원 결제"), 15000)
        self.assertEqual(parse_korean_amount("택시비 8천원"), 8000)
        self.assertEqual(parse_korean_amount("커피 4,500원"), 4500)

    def test_judge_locally_multi_action(self):
        base = datetime(2026, 12, 10, 9, 0, 0)
        res = judge_locally("내일 오후 3시에 팀 미팅 일정 잡아주고 회의록 템플릿도 만들어줘", base)
        self.assertEqual(res["intent"], "multi_action")
        self.assertEqual(len(res["actions"]), 2)
        self.assertEqual(res["actions"][0]["type"], "calendar_create")
        self.assertEqual(res["actions"][1]["type"], "doc_create")


class TestLocalAppServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmpdir.name)
        self.server = create_server("127.0.0.1", 0, base_dir=self.base_dir)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.timer_manager.cancel_all()
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _request(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_health_judge_execute_and_history_flow(self):
        status, health = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

        status, judged = self._request(
            "POST",
            "/api/judge",
            {"transcript": "오늘 점심 식사 1만 5천원 결제 가계부 시트에 기록해줘", "engine": "local"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(judged["engine"], "local-python")
        sheet_action = next(a for a in judged["actions"] if a["type"] == "sheet_append")

        status, executed = self._request("POST", "/api/execute", {"action": sheet_action})
        self.assertEqual(status, 200)
        self.assertTrue(executed["ok"])
        self.assertTrue(Path(executed["savedPath"]).exists())

        status, history = self._request("GET", "/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(len(history["items"]), 1)

        status, cleared = self._request("DELETE", "/api/history")
        self.assertEqual(status, 200)
        self.assertTrue(cleared["ok"])

    def _request_error(self, method: str, path: str, payload=None):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request(method, path, payload)
        err = ctx.exception
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()

    def _enable_wake_word(self):
        status, saved = self._request("POST", "/api/wake-word/config", {"enabled": True})
        self.assertEqual(status, 200)
        self.assertTrue(saved["enabled"])

    # --- Phase 2: wake word API -------------------------------------------------

    def test_wake_word_config_defaults(self):
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(status, 200)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["wakeWords"], ["자비스", "헤이 자비스"])
        self.assertAlmostEqual(cfg["sensitivity"], 0.75)
        self.assertTrue(cfg["prefixOnly"])
        self.assertEqual(cfg["state"], "idle")

    def test_wake_word_config_save_and_reload(self):
        payload = {"enabled": True, "wakeWords": ["비서야", "헤이 비서"], "sensitivity": 0.5, "prefixOnly": False}
        status, saved = self._request("POST", "/api/wake-word/config", payload)
        self.assertEqual(status, 200)
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(status, 200)
        for key, value in payload.items():
            self.assertEqual(cfg[key], value)

        # Persisted in SQLite: a fresh server on the same data dir sees the same settings.
        other = create_server("127.0.0.1", 0, base_dir=self.base_dir)
        try:
            thread = threading.Thread(target=other.serve_forever, daemon=True)
            thread.start()
            with urllib.request.urlopen(
                f"http://127.0.0.1:{other.server_address[1]}/api/wake-word/config", timeout=5
            ) as resp:
                reloaded = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(reloaded["wakeWords"], ["비서야", "헤이 비서"])
        finally:
            other.shutdown()
            other.server_close()

    def test_wake_word_config_rejects_short_words(self):
        for bad in (["야"], [""], []):
            status, body = self._request_error("POST", "/api/wake-word/config", {"wakeWords": bad})
            self.assertEqual(status, 400)
            self.assertIn("error", body)
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(cfg["wakeWords"], ["자비스", "헤이 자비스"])

    def test_wake_word_disabled_is_ignored(self):
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스 커피 4500원"})
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "ignored")
        self.assertEqual(res["reason"], "disabled")

    def test_wake_word_prompt_then_command(self):
        self._enable_wake_word()
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스"})
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "prompt_command")
        self.assertEqual(res["state"], "listening_command")

        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "내일 오후 3시 회의 잡아줘"})
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "execute_command")
        self.assertEqual(res["command"], "내일 오후 3시 회의 잡아줘")
        self.assertEqual(res["state"], "idle")

    def test_wake_word_continuous_utterance_strips_prefix(self):
        self._enable_wake_word()
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스 커피 4500원"})
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "execute_command")
        self.assertEqual(res["wake_word"], "자비스")
        self.assertEqual(res["command"], "커피 4500원")

    def test_wake_word_tts_echo_guard(self):
        self._enable_wake_word()
        status, res = self._request("POST", "/api/wake-word/tts", {"event": "start"})
        self.assertEqual(status, 200)
        self.assertEqual(res["state"], "speaking")

        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스"})
        self.assertEqual(res["action"], "ignored")
        self.assertEqual(res["reason"], "speaking_echo_guard")

        status, res = self._request("POST", "/api/wake-word/tts", {"event": "end"})
        self.assertEqual(res["state"], "idle")
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스"})
        self.assertEqual(res["action"], "ignored")
        self.assertEqual(res["reason"], "tts_cooldown")

        time.sleep(0.35)
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스"})
        self.assertEqual(res["action"], "prompt_command")

    def test_wake_word_tts_rejects_unknown_event(self):
        status, body = self._request_error("POST", "/api/wake-word/tts", {"event": "pause"})
        self.assertEqual(status, 400)

    # --- Phase 3: engine selection ----------------------------------------------

    def test_wake_word_config_reports_engine_and_availability(self):
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["engine"], "transcript")
        self.assertIn("openWakeWordAvailable", cfg)
        self.assertIsInstance(cfg["openWakeWordAvailable"], bool)
        self.assertEqual(cfg["activeEngine"], "transcript")

    def test_wake_word_engine_saved_with_safe_fallback(self):
        status, saved = self._request("POST", "/api/wake-word/config", {"engine": "auto"})
        self.assertEqual(status, 200)
        self.assertEqual(saved["engine"], "auto")
        expected = "openwakeword" if saved["openWakeWordAvailable"] else "transcript"
        self.assertEqual(saved["activeEngine"], expected)

        # Transcript processing keeps working whatever engine was requested.
        self._enable_wake_word()
        status, res = self._request("POST", "/api/wake-word/process", {"transcript": "자비스 오늘 일정 알려줘"})
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "execute_command")

        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(cfg["engine"], "auto")

    # --- Multi-turn context & shared wake settings ---------------------------------

    def _judge(self, transcript, **extra):
        status, judged = self._request("POST", "/api/judge", {"transcript": transcript, "engine": "local", **extra})
        self.assertEqual(status, 200)
        return judged

    def test_judge_uses_previous_turn_as_context(self):
        first = self._judge("내일 오후 3시 팀 미팅 잡아줘")
        cal = next(a for a in first["actions"] if a["type"] == "calendar_create")
        self.assertTrue(cal["payload"]["datetime"].endswith("T15:00:00"))

        second = self._judge("4시로 바꿔줘")
        self.assertEqual(second["intent"], "schedule")
        moved = second["actions"][0]["payload"]
        self.assertEqual(moved["title"], cal["payload"]["title"])
        self.assertEqual(moved["datetime"][:10], cal["payload"]["datetime"][:10])
        self.assertTrue(moved["datetime"].endswith("T16:00:00"))

        first = self._judge("점심 1만 5천원 결제")
        second = self._judge("2만원으로 수정해줘")
        self.assertEqual(second["actions"][0]["payload"]["amount"], 20000)

    def test_judge_use_context_false_is_single_turn(self):
        self._judge("내일 오후 3시 팀 미팅 잡아줘")
        single = self._judge("4시로 바꿔줘", useContext=False)
        self.assertNotIn("previousDatetime", json.dumps(single["actions"], ensure_ascii=False))

    def test_clearing_history_drops_context(self):
        self._judge("내일 오후 3시 팀 미팅 잡아줘")
        status, _ = self._request("DELETE", "/api/history")
        self.assertEqual(status, 200)
        res = self._judge("4시로 바꿔줘")
        self.assertNotIn("previousDatetime", json.dumps(res["actions"], ensure_ascii=False))

    def test_wake_settings_shared_with_overlay_storage(self):
        from backend.storage import LocalStorage
        from backend.wake_word import WAKE_WORD_SETTING_KEY, save_shared_wake_settings

        # Web -> SQLite
        status, _ = self._request("POST", "/api/wake-word/config", {"wakeWords": ["비서야"], "enabled": True})
        self.assertEqual(status, 200)
        overlay_storage = LocalStorage(self.base_dir)  # what the overlay opens
        self.assertEqual(overlay_storage.get_setting(WAKE_WORD_SETTING_KEY)["wakeWords"], ["비서야"])

        # Overlay -> SQLite -> web (no restart needed)
        save_shared_wake_settings(overlay_storage, {"enabled": False, "sensitivity": 0.4})
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertFalse(cfg["enabled"])
        self.assertAlmostEqual(cfg["sensitivity"], 0.4)
        self.assertEqual(cfg["wakeWords"], ["비서야"])

    def test_overlay_config_json_migrated_on_server_start(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            data_dir = Path(tmp.name) / "data"
            data_dir.mkdir(parents=True)
            (data_dir / "config.json").write_text(
                json.dumps({"wakeWordEnabled": True, "wakeWords": ["헤이 비서"], "wakeWordSensitivity": 0.55},
                           ensure_ascii=False),
                encoding="utf-8",
            )
            server = create_server("127.0.0.1", 0, base_dir=Path(tmp.name))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/wake-word/config") as resp:
                    cfg = json.loads(resp.read().decode("utf-8"))
            finally:
                server.shutdown()
                server.server_close()
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["wakeWords"], ["헤이 비서"])
            self.assertAlmostEqual(cfg["sensitivity"], 0.55)
        finally:
            tmp.cleanup()

    # --- Desktop commands ----------------------------------------------------------

    def test_judge_new_desktop_intents(self):
        cases = {
            "메모장 열어줘": ("app_launch", "app_launch"),
            "유튜브에서 로파이 음악 검색해줘": ("web_search", "web_search"),
            "10분 타이머 맞춰줘": ("timer", "timer_set"),
            "오늘 지출 얼마야?": ("query_history", "query_history"),
        }
        for transcript, (intent, action_type) in cases.items():
            status, judged = self._request("POST", "/api/judge", {"transcript": transcript, "engine": "local"})
            self.assertEqual(status, 200)
            self.assertEqual(judged["intent"], intent, transcript)
            self.assertEqual(judged["actions"][0]["type"], action_type)

    def test_execute_web_search_timer_and_query(self):
        status, res = self._request(
            "POST",
            "/api/execute",
            {"action": {"type": "web_search", "payload": {"engine": "naver", "query": "서울 날씨"}}},
        )
        self.assertEqual(status, 200)
        self.assertTrue(res["url"].startswith("https://search.naver.com/"))

        status, res = self._request(
            "POST",
            "/api/execute",
            {"action": {"type": "query_history", "payload": {"target": "expenses", "period": "today"}}},
        )
        self.assertEqual(status, 200)
        self.assertIn("0원 (0건)", res["message"])

        status, res = self._request(
            "POST",
            "/api/execute",
            {"action": {"type": "timer_set", "payload": {"seconds": 600, "label": "라면"}}},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["timer"]["label"], "라면")

        status, timers = self._request("GET", "/api/timers")
        self.assertEqual(status, 200)
        self.assertEqual([t["label"] for t in timers["active"]], ["라면"])
        self.assertEqual(timers["fired"], [])
        self.server.timer_manager.cancel_all()

    def test_timer_completion_is_reported(self):
        status, _ = self._request(
            "POST", "/api/execute", {"action": {"type": "timer_set", "payload": {"seconds": 1}}}
        )
        self.assertEqual(status, 200)
        deadline = time.time() + 4
        fired = []
        while time.time() < deadline and not fired:
            time.sleep(0.2)
            _, timers = self._request("GET", "/api/timers?since=0")
            fired = timers["fired"]
        self.assertEqual(fired[0]["message"], "타이머가 완료되었습니다.")
        self.assertEqual(timers["active"], [])

    def test_execute_rejects_unsafe_app_and_bad_timer(self):
        status, body = self._request_error(
            "POST",
            "/api/execute",
            {"action": {"type": "app_launch", "payload": {"app": "cmd /c del C:\\ /q"}}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "허용되지 않은 앱입니다.")

        status, body = self._request_error(
            "POST", "/api/execute", {"action": {"type": "timer_set", "payload": {"seconds": 0}}}
        )
        self.assertEqual(status, 400)
        status, body = self._request_error(
            "POST", "/api/execute", {"action": {"type": "timer_set", "payload": {"seconds": 86401}}}
        )
        self.assertEqual(status, 400)

    def test_wake_word_rejects_unknown_engine(self):
        status, body = self._request_error("POST", "/api/wake-word/config", {"engine": "invalid"})
        self.assertEqual(status, 400)
        self.assertIn("error", body)
        status, cfg = self._request("GET", "/api/wake-word/config")
        self.assertEqual(cfg["engine"], "transcript")


if __name__ == "__main__":
    unittest.main()
