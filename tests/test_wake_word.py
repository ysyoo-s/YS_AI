import struct
import unittest

from backend.wake_word import (
    AssistantState,
    AudioRingBuffer,
    OpenWakeWordEngine,
    TranscriptWakeWordEngine,
    WakeWordConfig,
    WakeWordMatcher,
    WakeWordStateMachine,
    build_wake_machine,
    default_wake_settings,
    is_openwakeword_available,
    normalize_wake_settings,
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


# ---------------------------------------------------------------------------
# Phase 3: ring buffer, offline engine (mock predictor), engine setting, fallback
# ---------------------------------------------------------------------------


def _pcm(samples):
    return struct.pack(f"<{len(samples)}h", *samples)


class MockPredictor:
    def __init__(self, scores):
        self.scores = scores
        self.frames = []

    def predict(self, frame):
        self.frames.append(list(frame))
        return dict(self.scores)


class TestAudioRingBuffer(unittest.TestCase):
    def test_default_capacity_is_two_seconds(self):
        self.assertEqual(AudioRingBuffer().capacity, 64000)

    def test_keeps_only_most_recent_audio(self):
        ring = AudioRingBuffer(seconds=2.0)
        first = b"\x01\x00" * 16000  # 1s
        second = b"\x02\x00" * 16000  # 1s
        third = b"\x03\x00" * 8000  # 0.5s
        for chunk in (first, second, third):
            ring.append(chunk)
        snap = ring.snapshot()
        self.assertEqual(len(snap), 64000)
        self.assertEqual(snap, first[16000:] + second + third)

    def test_single_oversized_append_and_clear(self):
        ring = AudioRingBuffer(seconds=0.5)
        ring.append(_pcm(range(10000)))
        snap = ring.snapshot()
        self.assertEqual(len(snap), 16000)
        self.assertEqual(snap, _pcm(range(2000, 10000)))
        ring.clear()
        self.assertEqual(ring.snapshot(), b"")
        ring.append(b"")
        self.assertEqual(len(ring), 0)


class TestOpenWakeWordEngine(unittest.TestCase):
    def test_detects_above_threshold(self):
        predictor = MockPredictor({"hey_jarvis": 0.9, "alexa": 0.2})
        engine = OpenWakeWordEngine(WakeWordConfig(sensitivity=0.75), predictor=predictor)
        res = engine.detect_from_pcm(_pcm([0, 1000, -1000, 32767, -32768]))
        self.assertTrue(res.matched)
        self.assertEqual(res.wake_word, "hey_jarvis")
        self.assertAlmostEqual(res.score, 0.9)
        self.assertEqual(predictor.frames[0], [0, 1000, -1000, 32767, -32768])

    def test_not_detected_below_threshold(self):
        engine = OpenWakeWordEngine(WakeWordConfig(sensitivity=0.75), predictor=MockPredictor({"hey_jarvis": 0.3}))
        res = engine.detect_from_pcm(_pcm([0] * 1280))
        self.assertFalse(res.matched)

    def test_sensitivity_threshold(self):
        engine = OpenWakeWordEngine(WakeWordConfig(sensitivity=0.75), predictor=MockPredictor({"hey_jarvis": 0.63}))
        self.assertAlmostEqual(engine.score_threshold(), 0.625)
        self.assertTrue(engine.detect_from_pcm(_pcm([0] * 1280)).matched)

        strict = OpenWakeWordEngine(WakeWordConfig(sensitivity=0.0), predictor=MockPredictor({"hey_jarvis": 0.63}))
        self.assertAlmostEqual(strict.score_threshold(), 1.0)
        self.assertFalse(strict.detect_from_pcm(_pcm([0] * 1280)).matched)

        lenient = OpenWakeWordEngine(WakeWordConfig(sensitivity=1.0), predictor=MockPredictor({"hey_jarvis": 0.5}))
        self.assertTrue(lenient.detect_from_pcm(_pcm([0] * 1280)).matched)

    def test_picks_best_model(self):
        engine = OpenWakeWordEngine(
            WakeWordConfig(), predictor=MockPredictor({"alexa": 0.7, "hey_jarvis": 0.95})
        )
        self.assertEqual(engine.detect_from_pcm(_pcm([0] * 1280)).wake_word, "hey_jarvis")

    def test_empty_input_returns_no_match_without_predicting(self):
        predictor = MockPredictor({"hey_jarvis": 0.99})
        engine = OpenWakeWordEngine(WakeWordConfig(), predictor=predictor)
        self.assertFalse(engine.detect_from_pcm(b"").matched)
        self.assertFalse(engine.detect_from_pcm(b"\x01").matched)
        self.assertEqual(predictor.frames, [])

    def test_text_detection_delegates_to_matcher(self):
        engine = OpenWakeWordEngine(WakeWordConfig(), predictor=MockPredictor({}))
        res = engine.detect_from_text("자비스 오늘 일정")
        self.assertTrue(res.matched)
        self.assertEqual(res.command, "오늘 일정")

    def test_state_machine_accepts_audio_detection(self):
        engine = OpenWakeWordEngine(WakeWordConfig(), predictor=MockPredictor({"hey_jarvis": 0.9}))
        sm = WakeWordStateMachine(WakeWordConfig(), engine=engine)
        sm.set_enabled(True)
        match = engine.detect_from_pcm(_pcm([0] * 1280))
        res = sm.on_wake_detected(match, now=100.0)
        self.assertEqual(res["action"], "prompt_command")
        res = sm.on_transcript("내일 일정 알려줘", now=101.0)
        self.assertEqual(res["action"], "execute_command")
        self.assertEqual(res["command"], "내일 일정 알려줘")
        sm.finish_processing(has_tts=False)

        # TTS echo guard also applies to audio detections.
        sm.on_tts_start()
        res = sm.on_wake_detected(match, now=110.0)
        self.assertEqual(res["reason"], "speaking_echo_guard")


class TestEngineSettings(unittest.TestCase):
    def test_default_engine_is_transcript(self):
        self.assertEqual(default_wake_settings()["engine"], "transcript")

    def test_valid_engines_accepted(self):
        for engine in ("transcript", "openwakeword", "auto"):
            settings, error = normalize_wake_settings({"engine": engine})
            self.assertEqual(error, "")
            self.assertEqual(settings["engine"], engine)

    def test_invalid_engines_rejected(self):
        for engine in ("invalid", "", None, 1, "OpenWakeWord"):
            settings, error = normalize_wake_settings({"engine": engine})
            self.assertIsNone(settings)
            self.assertTrue(error)

    def test_availability_probe_returns_bool(self):
        self.assertIsInstance(is_openwakeword_available(), bool)

    def test_fallback_when_package_missing(self):
        for engine in ("openwakeword", "auto"):
            settings, _ = normalize_wake_settings({"engine": engine, "enabled": True})
            machine = build_wake_machine(settings, available=lambda: False)
            self.assertEqual(machine.engine_name, "transcript")
            self.assertIsInstance(machine.engine, TranscriptWakeWordEngine)
            res = machine.on_transcript("자비스 오늘 일정", now=100.0)
            self.assertEqual(res["action"], "execute_command")

    def test_fallback_with_real_probe_never_crashes(self):
        settings, _ = normalize_wake_settings({"engine": "auto"})
        machine = build_wake_machine(settings)
        expected = "openwakeword" if is_openwakeword_available() else "transcript"
        self.assertEqual(machine.engine_name, expected)

    def test_offline_engine_used_when_available(self):
        settings, _ = normalize_wake_settings({"engine": "openwakeword"})
        machine = build_wake_machine(
            settings, available=lambda: True, predictor=MockPredictor({"hey_jarvis": 0.9})
        )
        self.assertEqual(machine.engine_name, "openwakeword")
        self.assertIsInstance(machine.engine, OpenWakeWordEngine)

    def test_transcript_engine_ignores_requested_availability(self):
        settings, _ = normalize_wake_settings({"engine": "transcript"})
        machine = build_wake_machine(settings, available=lambda: True)
        self.assertEqual(machine.engine_name, "transcript")


class TestOfflineWakeListener(unittest.TestCase):
    """Frame handling only; the sounddevice stream itself needs real hardware."""

    def _listener(self, scores, clock=None):
        from backend.native_voice import OfflineWakeListener

        detections = []
        engine = OpenWakeWordEngine(WakeWordConfig(), predictor=MockPredictor(scores))
        listener = OfflineWakeListener(
            engine,
            on_detected=lambda match, preroll: detections.append((match, preroll)),
            clock=clock or (lambda: 100.0),
        )
        return listener, detections

    def test_detection_passes_preroll(self):
        listener, detections = self._listener({"hey_jarvis": 0.9})
        frame = _pcm([5] * 1280)
        self.assertIsNotNone(listener.process_frame(frame))
        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0][1], frame)
        self.assertEqual(len(listener.ring), 0)

    def test_pause_drops_frames_and_cooldown(self):
        listener, detections = self._listener({"hey_jarvis": 0.9})
        listener.pause()
        self.assertIsNone(listener.process_frame(_pcm([5] * 1280)))
        listener.resume()
        listener.process_frame(_pcm([5] * 1280))
        listener.process_frame(_pcm([5] * 1280))  # same timestamp -> cooldown
        self.assertEqual(len(detections), 1)

    def test_resume_drops_stale_queued_frames(self):
        listener, detections = self._listener({"hey_jarvis": 0.9})
        for _ in range(5):
            listener._frames.put_nowait(_pcm([5] * 1280))  # captured before pause took effect
        listener.pause()
        listener.resume()
        self.assertTrue(listener._frames.empty())
        self.assertEqual(len(listener.ring), 0)
        self.assertFalse(listener.is_paused)
        self.assertEqual(detections, [])

    def test_silence_does_not_trigger(self):
        listener, detections = self._listener({"hey_jarvis": 0.1})
        for _ in range(30):
            listener.process_frame(_pcm([0] * 1280))
        self.assertEqual(detections, [])
        # 30 x 80ms = 2.4s of audio, but the pre-roll keeps only the last 2s.
        self.assertEqual(len(listener.ring), 64000)


if __name__ == "__main__":
    unittest.main()
