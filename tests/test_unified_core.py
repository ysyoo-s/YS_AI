"""Tests for PR 1 (ys_ai_openjavis_unified_plan.md):
- Eternal conversation keyword search (LocalStorage.search_history)
- Personas (jarvis / friday / coach)
- Dual-LLM thinkingLevel routing
- Expanded Windows PC control commands & apps + colloquial Korean phrases
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend import pc_control, personas  # noqa: E402
from backend.desktop_actions import ALLOWED_APPS, run_history_query  # noqa: E402
from backend.judgment_engine import (  # noqa: E402
    _build_llm_prompt,
    choose_gemini_thinking_level,
    judge_locally,
    judge_pc_command,
)
from backend.storage import LocalStorage  # noqa: E402


class _FakeSender:
    def __init__(self) -> None:
        self.calls = []

    def key_combo(self, keys):
        self.calls.append(("keys", tuple(keys)))


class TestEternalHistorySearch(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.storage = LocalStorage(Path(self.tmpdir.name))

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_search_history_by_keyword_and_period(self):
        self.storage.save_judgment(
            {
                "timestamp": "2026-12-10T10:00:00",
                "transcript": "내일 오후 3시 프로젝트 회의 잡아줘",
                "intent": "schedule",
                "summary": "프로젝트 회의 일정",
                "reply_text": "회의 일정을 잡았어요.",
            }
        )
        self.storage.save_judgment(
            {
                "timestamp": "2026-12-12T09:00:00",
                "transcript": "점심 커피 4500원 결제",
                "intent": "expense",
                "summary": "커피 지출",
                "reply_text": "기록했어요.",
            }
        )
        self.storage.save_judgment(
            {
                "timestamp": "2026-12-12T09:05:00",
                "transcript": "회의 관련 기록 알려줘",
                "intent": "query_history",
                "summary": "기록 조회",
                "reply_text": "찾아볼게요.",
            }
        )

        ref = datetime(2026, 12, 12, 12, 0, 0)
        found = self.storage.search_history(keyword="회의", period="all", today=ref)
        self.assertEqual(len(found), 1)
        self.assertIn("프로젝트 회의", found[0]["transcript"])

        today_only = self.storage.search_history(keyword="", period="today", today=ref)
        self.assertEqual(len(today_only), 1)
        self.assertIn("커피", today_only[0]["transcript"])

        res = run_history_query(self.storage, target="history", period="all", keyword="회의", today=ref)
        self.assertTrue(res["ok"])
        self.assertIn("회의", res["message"])
        self.assertEqual(len(res["items"]), 1)


class TestPersonasAndRouting(unittest.TestCase):
    def test_persona_resolution_and_fallback(self):
        self.assertEqual(personas.resolve_persona("friday"), "friday")
        self.assertEqual(personas.resolve_persona("COACH"), "coach")
        self.assertEqual(personas.resolve_persona("unknown"), "jarvis")
        self.assertEqual(personas.get_persona("friday")["voice"], "sunhi")
        self.assertEqual(personas.get_persona("jarvis")["voice"], "injoon")

    def test_dual_llm_thinking_level_routing(self):
        self.assertEqual(choose_gemini_thinking_level("오늘 점심 뭐 먹지?"), "minimal")
        self.assertEqual(choose_gemini_thinking_level("우리 프로젝트 아키텍처 비교 분석해줘"), "low")
        self.assertEqual(choose_gemini_thinking_level("가" * 85), "low")

    def test_prompt_includes_persona_and_pc_control_notice(self):
        prompt = _build_llm_prompt("창 닫기 해줘", persona="friday")
        self.assertIn("프라이데이", prompt)
        self.assertIn("Windows PC 제어", prompt)


class TestExpandedPCControl(unittest.TestCase):
    def test_colloquial_close_and_new_commands(self):
        cases = {
            "창 닫기 해줘": "close_window",
            "이거 닫아줘": "close_window",
            "화면 잠금 해줘": "lock_screen",
            "창 최대화해줘": "maximize_window",
            "왼쪽 반으로 붙여줘": "snap_left",
            "오른쪽 분할해줘": "snap_right",
            "탭 닫아줘": "close_tab",
            "새 탭 열어줘": "new_tab",
            "방금 닫은 탭 복구해줘": "reopen_tab",
            "다음 탭으로": "next_tab",
            "이전 탭으로": "prev_tab",
            "뒤로 가기": "browser_back",
            "앞으로 가기": "browser_forward",
            "새로고침 해줘": "refresh",
            "복사해줘": "copy",
            "붙여넣어줘": "paste",
            "실행 취소해줘": "undo",
            "전체 선택해줘": "select_all",
            "스크린샷 찍어줘": "screenshot",
        }
        for phrase, expected in cases.items():
            res = judge_pc_command(phrase)
            self.assertIsNotNone(res, f"failed to match: {phrase}")
            self.assertEqual(res["actions"][0]["payload"]["command"], expected, phrase)

    def test_new_commands_send_expected_key_combos(self):
        for cmd in ("maximize_window", "snap_left", "close_tab", "copy", "paste", "refresh", "screenshot"):
            sender = _FakeSender()
            res = pc_control.run_pc_command(cmd, sender=sender, elevation=lambda: (False, False))
            self.assertTrue(res["ok"], cmd)
            self.assertEqual(len(sender.calls), 1, cmd)

    def test_expanded_allowed_apps(self):
        for phrase, app_key in (
            ("작업 관리자 열어줘", "taskmgr"),
            ("카카오톡 켜줘", "kakaotalk"),
            ("엑셀 실행해줘", "excel"),
            ("디스코드 켜줘", "discord"),
        ):
            self.assertIn(app_key, ALLOWED_APPS)
            res = judge_locally(phrase)
            self.assertEqual(res["intent"], "app_launch", phrase)
            self.assertEqual(res["actions"][0]["payload"]["app"], app_key, phrase)


if __name__ == "__main__":
    unittest.main()
