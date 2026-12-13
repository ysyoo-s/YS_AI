"""Screen vision + click (plan: voice_pc_controller_plan.md, PR 2). No network, no real clicks."""

import base64
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend import pc_control  # noqa: E402
from backend.judgment_engine import (  # noqa: E402
    VISION_CLICK_QUOTA_MESSAGE,
    VISION_FALLBACK_MODELS,
    VISION_OLLAMA_FAILED_MESSAGE,
    VISION_QUOTA_MESSAGE,
    _normalize_llm_result,
    describe_screen,
    judge_utterance,
    judge_vision_command,
    locate_on_screen,
)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def fake_gemini(answer_text):
    """urlopen stand-in that records the request and answers with ``answer_text``."""
    seen = {}

    def urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        payload = {"candidates": [{"content": {"parts": [{"text": answer_text}]}}]}
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    return urlopen, seen


class FakeSender:
    def __init__(self, size=(2560, 1440)):
        self.size = size
        self.calls = []

    def screen_size(self):
        return self.size

    def click(self, x, y):
        self.calls.append(("click", x, y))


class VisionParsingTests(unittest.TestCase):
    def action(self, text):
        res = judge_vision_command(text)
        return res["actions"][0] if res else None

    def test_click_targets(self):
        cases = {
            "화면에서 설정 버튼 눌러줘": "설정 버튼",
            "저기 닫기 클릭해줘": "닫기",
            "확인 버튼 좀 눌러줘": "확인 버튼",
            "오른쪽 위 X 버튼을 클릭해": "오른쪽 위 X 버튼",
            "다음 버튼 눌러줘": "다음 버튼",
        }
        for text, target in cases.items():
            action = self.action(text)
            self.assertIsNotNone(action, text)
            self.assertEqual(action["type"], "vision_click", text)
            self.assertEqual(action["payload"]["target"], target, text)

    def test_describe(self):
        for text in ("지금 화면 뭐야?", "이 에러 설명해줘", "화면에 뭐라고 써 있는지 읽어줘", "오류 메시지 해석해줘"):
            action = self.action(text)
            self.assertIsNotNone(action, text)
            self.assertEqual(action["type"], "vision_describe", text)
            self.assertEqual(action["payload"]["question"], text)

    def test_not_vision(self):
        for text in ("바탕화면 보여줘", "화면 잠가줘", "볼륨 올려줘", "유튜브 켜줘", "커피 4500원 지출 기록해줘", "눌러줘"):
            self.assertIsNone(judge_vision_command(text), text)

    def test_routing_on_every_engine(self):
        with mock.patch("backend.judgment_engine.judge_with_gemini") as gemini:
            res = judge_utterance("화면에서 설정 버튼 눌러줘", engine="gemini", gemini_api_key="k")
        gemini.assert_not_called()
        self.assertEqual(res["intent"], "screen_vision")
        # PC phrases still work, and a click verb wins over "다음 곡"-style matches.
        self.assertEqual(judge_utterance("바탕화면 보여줘", engine="local")["actions"][0]["type"], "pc_control")
        self.assertEqual(judge_utterance("다음 버튼 눌러줘", engine="local")["actions"][0]["type"], "vision_click")

    def test_llm_cannot_inject_screen_actions(self):
        parsed = {"actions": [{"type": "vision_click", "payload": {"x": 1, "y": 1}}, {"type": "vision_describe"}]}
        self.assertEqual(_normalize_llm_result(parsed, "x", "gemini")["actions"], [])


class GeminiVisionTests(unittest.TestCase):
    def test_locate_request_and_answer(self):
        urlopen, seen = fake_gemini('{"found": true, "x": 950, "y": 20, "label": "설정"}')
        res = locate_on_screen(b"\xff\xd8jpeg", "secret-key", "설정 버튼", urlopen=urlopen)
        self.assertEqual(res, {"found": True, "x": 950.0, "y": 20.0, "label": "설정"})
        self.assertNotIn("secret-key", seen["url"])  # key travels in a header, not the URL
        self.assertEqual(seen["headers"]["x-goog-api-key"], "secret-key")
        parts = seen["body"]["contents"][0]["parts"]
        self.assertEqual(base64.b64decode(parts[0]["inline_data"]["data"]), b"\xff\xd8jpeg")
        self.assertEqual(parts[0]["inline_data"]["mime_type"], "image/jpeg")
        self.assertIn("설정 버튼", parts[1]["text"])
        self.assertEqual(seen["body"]["generationConfig"]["responseMimeType"], "application/json")

    def test_locate_rejects_bad_answers(self):
        for answer in (
            '{"found": false}',
            '{"found": true, "x": 1200, "y": 10}',
            '{"found": true, "x": "왼쪽", "y": 10}',
            "not json",
        ):
            urlopen, _ = fake_gemini(answer)
            self.assertFalse(locate_on_screen(b"img", "k", "확인", urlopen=urlopen)["found"], answer)

    def test_describe(self):
        urlopen, seen = fake_gemini("  메모장이 열려 있어요.  ")
        self.assertEqual(describe_screen(b"img", "k", "지금 화면 뭐야?", urlopen=urlopen), "메모장이 열려 있어요.")
        self.assertNotIn("responseMimeType", seen["body"]["generationConfig"])
        self.assertIn("지금 화면 뭐야?", seen["body"]["contents"][0]["parts"][1]["text"])

    def test_missing_key(self):
        urlopen = mock.Mock()
        with self.assertRaises(ValueError):
            describe_screen(b"img", "  ", urlopen=urlopen)
        urlopen.assert_not_called()


class VisionQuotaTests(unittest.TestCase):
    """HTTP 429 / 404: next Gemini model -> local Ollama -> Korean guidance."""

    def run_vision(self, *replies, ollama=False, call=describe_screen, **kw):
        """``replies``: an HTTP error code or a response payload for each request in turn."""
        self.requests = []
        queue = list(replies)

        def urlopen(req, timeout=None):
            self.requests.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            reply = queue.pop(0)
            if isinstance(reply, int):
                error = urllib.error.HTTPError(req.full_url, reply, "Too Many Requests", {}, io.BytesIO())
                self.addCleanup(error.close)
                raise error
            return FakeResponse(json.dumps(reply).encode("utf-8"))

        with mock.patch("backend.judgment_engine.is_ollama_available", return_value=ollama):
            return call(b"img", "k", "설정 버튼", urlopen=urlopen, **kw)

    GEMINI = {"candidates": [{"content": {"parts": [{"text": "메모장이에요."}]}}]}

    def test_next_model_on_429_or_404(self):
        for code in (429, 404):
            self.assertEqual(self.run_vision(code, self.GEMINI), "메모장이에요.")
            for (url, body), model in zip(self.requests, VISION_FALLBACK_MODELS, strict=True):
                self.assertIn(f"/{model}:", url)
                self.assertEqual(body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})

    def test_ollama_when_every_model_is_out_of_quota(self):
        res = self.run_vision(429, 429, {"response": "계산기예요."}, ollama=True, ollama_model="llava")
        self.assertEqual(res, "계산기예요.")
        url, body = self.requests[-1]
        self.assertEqual(url, "http://127.0.0.1:11434/api/generate")
        self.assertEqual(body["model"], "llava")
        self.assertEqual(base64.b64decode(body["images"][0]), b"img")

    def test_korean_guidance_when_nothing_is_left(self):
        for replies, ollama, message in (
            ((429, 429), False, VISION_QUOTA_MESSAGE),
            ((429, 404), False, VISION_QUOTA_MESSAGE),
            ((429, 429, 404), True, VISION_OLLAMA_FAILED_MESSAGE),
        ):
            with self.assertRaises(RuntimeError) as caught:
                self.run_vision(*replies, ollama=ollama)
            self.assertEqual(str(caught.exception), message)

    def test_click_never_uses_ollama(self):
        with self.assertRaises(RuntimeError) as caught:
            self.run_vision(429, 429, ollama=True, call=locate_on_screen)
        self.assertEqual(str(caught.exception), VISION_CLICK_QUOTA_MESSAGE)
        self.assertEqual(len(self.requests), 2)

    def test_other_errors_are_not_hidden(self):
        for replies in ((403,), (404, 404)):
            with self.assertRaises(urllib.error.HTTPError):
                self.run_vision(*replies, ollama=True)
            self.assertEqual(len(self.requests), len(replies))


class VisionClickTests(unittest.TestCase):
    def test_normalized_to_pixels(self):
        self.assertEqual(pc_control.normalized_to_pixels(500, 500, (1920, 1080)), (960, 540))
        self.assertEqual(pc_control.normalized_to_pixels(0, 0, (1920, 1080)), (0, 0))
        self.assertEqual(pc_control.normalized_to_pixels(1000, 1000, (1920, 1080)), (1919, 1079))
        self.assertIsNone(pc_control.normalized_to_pixels(1001, 5, (1920, 1080)))
        self.assertIsNone(pc_control.normalized_to_pixels(None, 5, (1920, 1080)))
        self.assertIsNone(pc_control.normalized_to_pixels(5, 5, (0, 0)))

    def test_click_needs_confirmation(self):
        self.assertTrue(pc_control.needs_confirmation("vision_click"))
        self.assertFalse(pc_control.is_safe("vision_click"))

    def test_click_converts_to_physical_pixels(self):
        sender = FakeSender((2560, 1440))
        res = pc_control.run_pc_command(
            "vision_click", {"x": 950, "y": 20, "target": "설정"}, sender=sender, elevation=lambda: (False, False)
        )
        self.assertTrue(res["ok"])
        self.assertEqual(sender.calls, [("click", 2432, 29)])
        self.assertIn("설정", res["message"])

    def test_bad_point_never_clicks(self):
        sender = FakeSender()
        res = pc_control.run_pc_command("vision_click", {"x": -3, "y": 2}, sender=sender, elevation=lambda: (False, False))
        self.assertFalse(res["ok"])
        self.assertEqual(sender.calls, [])

    def test_uipi_blocks_click_on_elevated_window(self):
        sender = FakeSender()
        res = pc_control.run_pc_command("vision_click", {"x": 5, "y": 5}, sender=sender, elevation=lambda: (False, True))
        self.assertEqual(res["message"], pc_control.UIPI_MESSAGE)
        self.assertEqual(sender.calls, [])


if __name__ == "__main__":
    unittest.main()
