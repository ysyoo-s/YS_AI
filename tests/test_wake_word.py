import unittest

from backend.wake_word import (
    AssistantState,
    WakeWordConfig,
    WakeWordMatcher,
    WakeWordStateMachine,
    validate_wake_word,
)


class TestWakeWordMatcher(unittest.TestCase):
    def setUp(self):
        self.matcher = WakeWordMatcher()

    def test_standalone_wake_word(self):
        res = self.matcher.match("자비스")
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "자비스")
        self.assertEqual(res.command, "")

    def test_wake_word_with_inline_command(self):
        res = self.matcher.match("자비스, 내일 오후 3시 회의 일정 잡아줘")
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "자비스")
        self.assertEqual(res.command, "내일 오후 3시 회의 일정 잡아줘")

    def test_korean_particle_suffix(self):
        res = self.matcher.match("자비스야 오늘 지출 정리해줘")
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "자비스")
        self.assertEqual(res.command, "오늘 지출 정리해줘")

    def test_multi_word_wake_word_preferred(self):
        res = self.matcher.match("헤이 자비스 오늘 날씨 알려줘")
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "헤이 자비스")
        self.assertEqual(res.command, "오늘 날씨 알려줘")

    def test_alias_matching(self):
        res = self.matcher.match("자비서 메모 열어줘")
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "자비스")
        self.assertEqual(res.command, "메모 열어줘")

    def test_prefix_only_blocks_mid_sentence_false_positive(self):
        res = self.matcher.match("어제 영화에서 자비스가 나왔어")
        self.assertFalse(res.matched)

    def test_validate_wake_word(self):
        ok, _ = validate_wake_word("자비스")
        self.assertTrue(ok)
        ok_short, msg = validate_wake_word("야")
        self.assertFalse(ok_short)
        self.assertTrue(len(msg) > 0)


class TestWakeWordStateMachine(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.config = WakeWordConfig(
            cooldown_seconds=1.5,
            command_timeout_seconds=4.0,
            tts_cooldown_seconds=0.3,
        )
        self.sm = WakeWordStateMachine(config=self.config, clock=lambda: self.now)

    def test_standalone_then_command_flow(self):
        r1 = self.sm.on_transcript("자비스", now=100.0)
        self.assertEqual(r1["action"], "prompt_command")
        self.assertEqual(self.sm.state, AssistantState.LISTENING_COMMAND)

        r2 = self.sm.on_transcript("오늘 일정 알려줘", now=101.0)
        self.assertEqual(r2["action"], "execute_command")
        self.assertEqual(r2["command"], "오늘 일정 알려줘")
        self.assertEqual(self.sm.state, AssistantState.PROCESSING)

    def test_inline_command_executes_immediately(self):
        res = self.sm.on_transcript("자비스 커피 4500원 기록해줘", now=100.0)
        self.assertEqual(res["action"], "execute_command")
        self.assertEqual(res["command"], "커피 4500원 기록해줘")
        self.assertEqual(self.sm.state, AssistantState.PROCESSING)

    def test_cooldown_blocks_rapid_retrigger(self):
        r1 = self.sm.on_transcript("자비스 메모", now=100.0)
        self.assertEqual(r1["action"], "execute_command")
        self.sm.finish_processing(has_tts=False, now=100.2)

        r2 = self.sm.on_transcript("자비스 메모", now=100.8)
        self.assertEqual(r2["action"], "ignored")
        self.assertEqual(r2["reason"], "cooldown")

        r3 = self.sm.on_transcript("자비스 메모", now=102.0)
        self.assertEqual(r3["action"], "execute_command")

    def test_tts_echo_guard_and_post_tts_cooldown(self):
        self.sm.on_tts_start(now=100.0)
        r_speaking = self.sm.on_transcript("자비스", now=100.5)
        self.assertEqual(r_speaking["action"], "ignored")
        self.assertEqual(r_speaking["reason"], "speaking_echo_guard")

        self.sm.on_tts_end(now=102.0)
        r_cooldown = self.sm.on_transcript("자비스", now=102.1)
        self.assertEqual(r_cooldown["action"], "ignored")
        self.assertEqual(r_cooldown["reason"], "tts_cooldown")

        r_ok = self.sm.on_transcript("자비스", now=102.5)
        self.assertEqual(r_ok["action"], "prompt_command")

    def test_listening_timeout_returns_to_idle(self):
        self.sm.on_transcript("자비스", now=100.0)
        self.assertEqual(self.sm.state, AssistantState.LISTENING_COMMAND)

        timed_out = self.sm.check_timeout(now=104.5)
        self.assertTrue(timed_out)
        self.assertEqual(self.sm.state, AssistantState.IDLE)

    def test_privacy_toggle_disables_detection(self):
        self.sm.set_enabled(False)
        res = self.sm.on_transcript("자비스 오늘 일정", now=100.0)
        self.assertEqual(res["action"], "ignored")
        self.assertEqual(res["reason"], "disabled")


if __name__ == "__main__":
    unittest.main()
