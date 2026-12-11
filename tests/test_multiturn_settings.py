import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.judgment_engine import (  # noqa: E402
    _build_llm_prompt,
    format_context_block,
    judge_locally,
    judge_utterance,
)
from backend.storage import LocalStorage  # noqa: E402
from backend.wake_word import (  # noqa: E402
    WAKE_WORD_SETTING_KEY,
    default_wake_settings,
    load_shared_wake_settings,
    save_shared_wake_settings,
    wake_settings_from_legacy_config,
    wake_settings_to_config,
)

BASE = datetime(2026, 12, 10, 9, 0, 0)  # Thursday


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = LocalStorage(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def judge_and_save(self, text):
        res = judge_locally(text, BASE, context=self.storage.get_recent_context(limit=4))
        self.storage.save_judgment(res)
        return res


class TestRecentContext(StorageCase):
    def test_empty(self):
        self.assertEqual(self.storage.get_recent_context(), [])

    def test_oldest_to_newest_and_limit(self):
        for text in ("첫째 메모 정리해줘", "둘째 메모 정리해줘", "셋째 메모 정리해줘", "넷째 메모 정리해줘", "다섯째 메모 정리해줘"):
            self.storage.save_judgment(judge_locally(text, BASE))
        ctx = self.storage.get_recent_context(limit=4)
        self.assertEqual(
            [c["transcript"] for c in ctx],
            ["둘째 메모 정리해줘", "셋째 메모 정리해줘", "넷째 메모 정리해줘", "다섯째 메모 정리해줘"],
        )
        self.assertEqual(set(ctx[0]), {"transcript", "intent", "summary", "reply_text", "actions"})
        self.assertEqual(ctx[-1]["actions"][0]["type"], "doc_create")
        self.assertEqual(len(self.storage.get_recent_context(limit=2)), 2)
        self.assertEqual(self.storage.get_recent_context(limit=0), [])

    def test_clear_history_clears_context(self):
        self.storage.save_judgment(judge_locally("메모 정리해줘", BASE))
        self.storage.clear_history()
        self.assertEqual(self.storage.get_recent_context(), [])


class TestLocalFollowUps(StorageCase):
    def test_schedule_time_change_keeps_date_and_afternoon(self):
        first = self.judge_and_save("내일 오후 3시 팀 미팅 잡아줘")
        cal = next(a for a in first["actions"] if a["type"] == "calendar_create")
        self.assertEqual(cal["payload"]["datetime"], "2026-12-11T15:00:00")

        second = self.judge_and_save("4시로 바꿔줘")
        self.assertEqual(second["intent"], "schedule")
        new_cal = second["actions"][0]
        self.assertEqual(new_cal["type"], "calendar_create")
        self.assertEqual(new_cal["payload"]["datetime"], "2026-12-11T16:00:00")
        self.assertEqual(new_cal["payload"]["title"], cal["payload"]["title"])
        self.assertEqual(new_cal["payload"]["previousDatetime"], "2026-12-11T15:00:00")

        # Chained follow-up uses the newest turn.
        third = self.judge_and_save("모레로 옮겨줘")
        self.assertEqual(third["actions"][0]["payload"]["datetime"], "2026-12-12T16:00:00")

        fourth = self.judge_and_save("오전 10시 반으로 변경해줘")
        self.assertEqual(fourth["actions"][0]["payload"]["datetime"], "2026-12-12T10:30:00")

    def test_expense_amount_change(self):
        first = self.judge_and_save("점심 1만 5천원 결제")
        sheet = next(a for a in first["actions"] if a["type"] == "sheet_append")
        self.assertEqual(sheet["payload"]["amount"], 15000)

        second = self.judge_and_save("2만원으로 수정해줘")
        self.assertEqual(second["intent"], "expense")
        new_sheet = second["actions"][0]
        self.assertEqual(new_sheet["payload"]["amount"], 20000)
        self.assertEqual(new_sheet["payload"]["category"], sheet["payload"]["category"])
        self.assertEqual(new_sheet["payload"]["memo"], sheet["payload"]["memo"])
        self.assertEqual(new_sheet["payload"]["previousAmount"], 15000)
        self.assertIn("20,000원", new_sheet["title"])

    def test_no_context_falls_back_safely(self):
        res = judge_locally("4시로 바꿔줘", BASE, context=[])
        self.assertNotIn("previousDatetime", str(res["actions"]))
        res = judge_locally("4시로 바꿔줘", BASE, context=None)
        self.assertIn(res["intent"], {"schedule", "question"})

    def test_independent_command_is_not_a_followup(self):
        self.judge_and_save("내일 오후 3시 팀 미팅 잡아줘")
        res = self.judge_and_save("메모장 열어줘")
        self.assertEqual(res["intent"], "app_launch")

    def test_followup_needs_edit_verb_and_matching_previous_turn(self):
        self.judge_and_save("내일 오후 3시 팀 미팅 잡아줘")
        res = self.judge_and_save("4시 회의록 만들어줘")  # no edit verb -> normal rules
        self.assertNotIn("previousDatetime", str(res["actions"]))

        self.judge_and_save("회의록 정리해줘")  # previous turn is now a memo
        res = self.judge_and_save("4시로 바꿔줘")
        self.assertNotIn("previousDatetime", str(res["actions"]))

    def test_judge_utterance_passes_context_to_local_engine(self):
        first = judge_utterance("내일 오후 3시 팀 미팅 잡아줘", engine="local")
        ctx = [{"transcript": first["transcript"], "intent": first["intent"], "summary": "", "reply_text": "",
                "actions": first["actions"]}]
        res = judge_utterance("4시로 바꿔줘", engine="local", context=ctx)
        self.assertEqual(res["actions"][0]["payload"]["datetime"][11:16], "16:00")
        # Without context it behaves exactly as before.
        self.assertNotIn("previousDatetime", str(judge_utterance("4시로 바꿔줘", engine="local")["actions"]))


class TestLlmPromptContext(unittest.TestCase):
    def test_prompt_without_context_unchanged(self):
        self.assertNotIn("[최근 대화 기록]", _build_llm_prompt("안녕"))
        self.assertEqual(format_context_block([]), "")

    def test_prompt_includes_recent_turns_and_instruction(self):
        ctx = [
            {
                "transcript": "내일 오후 3시 팀 미팅 잡아줘",
                "intent": "schedule",
                "summary": "팀 미팅",
                "reply_text": "일정을 준비했습니다.",
                "actions": [{"type": "calendar_create", "title": "팀 미팅",
                             "payload": {"datetime": "2026-12-11T15:00:00"}}],
            }
        ]
        prompt = _build_llm_prompt("4시로 바꿔줘", ctx)
        self.assertIn("[최근 대화 기록]", prompt)
        self.assertIn("내일 오후 3시 팀 미팅 잡아줘", prompt)
        self.assertIn("2026-12-11T15:00:00", prompt)
        self.assertIn("후속 지시", prompt)
        self.assertLess(prompt.index("[최근 대화 기록]"), prompt.index('사용자 발화: "4시로 바꿔줘"'))

    def test_turns_and_lengths_are_limited(self):
        long_text = "가" * 1000
        ctx = [
            {"transcript": f"{i}번 {long_text}", "intent": "memo", "summary": long_text, "reply_text": long_text,
             "actions": []}
            for i in range(6)
        ]
        block = format_context_block(ctx)
        self.assertNotIn("0번", block)
        self.assertNotIn("1번", block)
        self.assertIn("2번", block)
        self.assertIn("5번", block)
        for line in block.splitlines():
            if line[:2] in {"1.", "2.", "3.", "4."}:
                self.assertLess(len(line), 4 * 200 + 120)
        self.assertNotIn("가" * 201, block)


class TestUnifiedWakeSettings(StorageCase):
    def test_config_json_is_migrated_once(self):
        legacy = {"wakeWordEnabled": True, "wakeWords": ["비서야", "헤이 비서"], "wakeWordSensitivity": 0.6,
                  "wakeWordEngine": "auto", "freeRoam": True}
        self.assertIsNone(self.storage.get_setting(WAKE_WORD_SETTING_KEY))
        settings = load_shared_wake_settings(self.storage, legacy)
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["wakeWords"], ["비서야", "헤이 비서"])
        self.assertEqual(settings["engine"], "auto")
        self.assertEqual(self.storage.get_setting(WAKE_WORD_SETTING_KEY), settings)

        # Second load ignores config.json (stored value is the source of truth).
        again = load_shared_wake_settings(self.storage, {"wakeWordEnabled": False, "wakeWords": ["다른말"]})
        self.assertEqual(again, settings)

    def test_corrupted_legacy_config_falls_back_to_defaults(self):
        settings = load_shared_wake_settings(self.storage, {"wakeWordEnabled": True, "wakeWords": ["야"]})
        self.assertEqual(settings["wakeWords"], default_wake_settings()["wakeWords"])
        self.assertTrue(settings["enabled"])
        settings2 = load_shared_wake_settings(LocalStorage(tempfile.mkdtemp()), "not a dict")
        self.assertEqual(settings2, default_wake_settings())

    def test_corrupted_stored_value_is_repaired(self):
        self.storage.set_setting(WAKE_WORD_SETTING_KEY, {"enabled": "yes", "wakeWords": 3})
        settings = load_shared_wake_settings(self.storage)
        self.assertEqual(settings, default_wake_settings())
        self.assertEqual(self.storage.get_setting(WAKE_WORD_SETTING_KEY), settings)

    def test_overlay_and_web_round_trip(self):
        load_shared_wake_settings(self.storage, {})
        # Overlay saves through its config keys...
        overlay_cfg = {"wakeWordEnabled": True, "wakeWords": ["자비스"], "wakeWordSensitivity": 0.5,
                       "wakeWordEngine": "transcript", "micDeviceIndex": 2}
        saved, error = save_shared_wake_settings(self.storage, wake_settings_from_legacy_config(overlay_cfg))
        self.assertEqual(error, "")
        self.assertEqual(self.storage.get_setting(WAKE_WORD_SETTING_KEY)["sensitivity"], 0.5)
        # ...and reads the web's change back as config keys.
        save_shared_wake_settings(self.storage, {"enabled": False, "wakeWords": ["헤이 비서"]})
        cfg = wake_settings_to_config(load_shared_wake_settings(self.storage))
        self.assertEqual(cfg["wakeWordEnabled"], False)
        self.assertEqual(cfg["wakeWords"], ["헤이 비서"])
        self.assertEqual(cfg["wakeWordSensitivity"], 0.5)
        self.assertNotIn("micDeviceIndex", cfg)

    def test_invalid_update_is_rejected_without_overwriting(self):
        load_shared_wake_settings(self.storage, {"wakeWords": ["자비스"]})
        saved, error = save_shared_wake_settings(self.storage, {"wakeWords": ["야"]})
        self.assertIsNone(saved)
        self.assertTrue(error)
        self.assertEqual(self.storage.get_setting(WAKE_WORD_SETTING_KEY)["wakeWords"], ["자비스"])


if __name__ == "__main__":
    unittest.main()
