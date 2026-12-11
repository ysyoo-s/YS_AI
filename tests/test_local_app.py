import json
import tempfile
import threading
import unittest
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


if __name__ == "__main__":
    unittest.main()
