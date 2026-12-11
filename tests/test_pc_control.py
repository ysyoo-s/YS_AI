"""Voice PC control (plan: voice_pc_controller_plan.md, PR 1).

Everything runs against fakes: no real key presses, no schtasks, no UAC prompt, no audio.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend import native_voice, pc_control, startup  # noqa: E402
from backend.judgment_engine import _normalize_llm_result, judge_pc_command, judge_utterance  # noqa: E402
from backend.wake_word import (  # noqa: E402
    CONFIRM_TIMEOUT_SECONDS,
    AssistantState,
    WakeWordStateMachine,
    classify_confirmation,
)


class FakeSender:
    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self.fail = fail

    def key_combo(self, keys):
        self.calls.append(("keys", tuple(keys)))

    def wheel(self, delta):
        self.calls.append(("wheel", delta))

    def lock(self):
        if self.fail:
            raise OSError(5, "denied")
        self.calls.append(("lock",))

    def set_clipboard(self, text):
        self.calls.append(("clipboard", text))

    def open_path(self, target):
        self.calls.append(("open", target))


NOT_ELEVATED = lambda: (False, False)  # noqa: E731


def run(command, payload=None, sender=None, elevation=NOT_ELEVATED):
    sender = sender or FakeSender()
    return pc_control.run_pc_command(command, payload, sender=sender, elevation=elevation), sender


class PcControlTests(unittest.TestCase):
    def test_tiers_cover_every_command_once(self):
        self.assertEqual(pc_control.SAFE_COMMANDS | pc_control.CONFIRM_COMMANDS, set(pc_control.COMMAND_LABELS))
        self.assertFalse(pc_control.SAFE_COMMANDS & pc_control.CONFIRM_COMMANDS)
        for command in ("close_window", "lock_screen", "type_text"):
            self.assertTrue(pc_control.needs_confirmation(command))

    def test_volume_and_media_keys(self):
        res, sender = run("volume_up")
        self.assertTrue(res["ok"])
        self.assertEqual(sender.calls, [("keys", (0xAF,))] * pc_control.VOLUME_STEPS)
        _, sender = run("volume_mute")
        self.assertEqual(sender.calls, [("keys", (0xAD,))])
        _, sender = run("media_next")
        self.assertEqual(sender.calls, [("keys", (0xB0,))])

    def test_window_shortcuts(self):
        self.assertEqual(run("show_desktop")[1].calls, [("keys", (0x5B, 0x44))])
        self.assertEqual(run("switch_window")[1].calls, [("keys", (0x12, 0x09))])
        self.assertEqual(run("minimize_window")[1].calls, [("keys", (0x5B, 0x28))])
        self.assertEqual(run("close_window")[1].calls, [("keys", (0x12, 0x73))])

    def test_scroll_direction(self):
        self.assertGreater(run("scroll_up")[1].calls[0][1], 0)
        self.assertLess(run("scroll_down")[1].calls[0][1], 0)

    def test_open_folder_allowlist_only(self):
        res, sender = run("open_folder", {"folder": "downloads"})
        self.assertTrue(res["ok"])
        self.assertEqual(sender.calls, [("open", "shell:Downloads")])
        res, sender = run("open_folder", {"folder": "C:\\Windows\\System32"})
        self.assertFalse(res["ok"])
        self.assertEqual(sender.calls, [])

    def test_type_text_uses_clipboard_then_ctrl_v(self):
        res, sender = run("type_text", {"text": "안녕하세요"})
        self.assertTrue(res["ok"])
        self.assertEqual(sender.calls, [("clipboard", "안녕하세요"), ("keys", (0x11, 0x56))])
        self.assertFalse(run("type_text", {"text": "  "})[0]["ok"])
        self.assertFalse(run("type_text", {"text": "가" * (pc_control.MAX_TYPE_TEXT + 1)})[0]["ok"])

    def test_unknown_command_rejected(self):
        for command in ("shutdown", "delete_file", "run_shell", ""):
            res, sender = run(command)
            self.assertFalse(res["ok"])
            self.assertEqual(sender.calls, [])

    def test_os_error_becomes_message(self):
        res, _ = run("lock_screen", sender=FakeSender(fail=True))
        self.assertFalse(res["ok"])
        self.assertIn("실패", res["message"])

    def test_non_windows_fallback(self):
        res = pc_control.run_pc_command("volume_up", platform="linux")
        self.assertEqual(res, {"ok": False, "message": pc_control.NON_WINDOWS_MESSAGE, "command": "volume_up"})
        self.assertFalse(pc_control.is_process_elevated(platform="linux"))
        self.assertFalse(pc_control.is_foreground_elevated(platform="darwin"))


class UipiTests(unittest.TestCase):
    def test_elevated_foreground_blocks_window_input(self):
        res, sender = run("close_window", elevation=lambda: (False, True))
        self.assertFalse(res["ok"])
        self.assertEqual(res["message"], pc_control.UIPI_MESSAGE)
        self.assertEqual(sender.calls, [])

    def test_elevated_self_can_drive_elevated_window(self):
        res, sender = run("scroll_down", elevation=lambda: (True, True))
        self.assertTrue(res["ok"])
        self.assertEqual(len(sender.calls), 1)

    def test_global_keys_skip_the_uipi_probe(self):
        probe = mock.Mock(return_value=(False, True))
        res, _ = run("volume_up", elevation=probe)
        self.assertTrue(res["ok"])
        probe.assert_not_called()


class Completed(SimpleNamespace):
    pass


class ElevatedStartupTests(unittest.TestCase):
    def test_create_args(self):
        args = startup.build_schtasks_args(True, '"C:\\Apps\\VoiceAIAssistant.exe"')
        self.assertEqual(
            args,
            ["schtasks", "/Create", "/TN", "VoiceAIAssistant", "/TR", '"C:\\Apps\\VoiceAIAssistant.exe"',
             "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"],
        )
        self.assertEqual(startup.build_schtasks_args(False), ["schtasks", "/Delete", "/TN", "VoiceAIAssistant", "/F"])

    def test_elevated_process_runs_schtasks_directly(self):
        runner = mock.Mock(return_value=Completed(returncode=0, stdout="", stderr=""))
        ok, message = startup.set_elevated_startup_enabled(
            True, '"x.exe"', platform="win32", runner=runner, elevated=True
        )
        self.assertTrue(ok)
        self.assertIn("켰습니다", message)
        self.assertEqual(runner.call_args[0][0][:2], ["schtasks", "/Create"])

    def test_schtasks_failure_reported(self):
        runner = mock.Mock(return_value=Completed(returncode=1, stdout="", stderr="액세스가 거부되었습니다."))
        ok, message = startup.set_elevated_startup_enabled(False, platform="win32", runner=runner, elevated=True)
        self.assertFalse(ok)
        self.assertIn("액세스가 거부", message)

    def test_not_elevated_asks_uac_once_with_runas(self):
        shell_execute = mock.Mock(return_value=42)
        runner = mock.Mock()
        ok, message = startup.set_elevated_startup_enabled(
            True, '"C:\\My Apps\\v.exe"', platform="win32", runner=runner, elevated=False, shell_execute=shell_execute
        )
        self.assertTrue(ok)
        self.assertIn("관리자 승인", message)
        runner.assert_not_called()
        shell_execute.assert_called_once()
        _hwnd, verb, exe, params, _cwd, _show = shell_execute.call_args[0]
        self.assertEqual((verb, exe), ("runas", "schtasks"))
        self.assertIn("/RL HIGHEST", params)
        self.assertIn('"\\"C:\\My Apps\\v.exe\\""', params)  # the quoted path survives as one /TR value

    def test_uac_declined(self):
        ok, message = startup.set_elevated_startup_enabled(
            True, '"x.exe"', platform="win32", elevated=False, shell_execute=mock.Mock(return_value=5)
        )
        self.assertFalse(ok)
        self.assertIn("취소", message)

    def test_query_and_non_windows(self):
        self.assertTrue(startup.is_elevated_startup_enabled(platform="win32", runner=lambda a: Completed(returncode=0)))
        self.assertFalse(startup.is_elevated_startup_enabled(platform="win32", runner=lambda a: Completed(returncode=1)))
        self.assertFalse(startup.is_elevated_startup_enabled(platform="linux"))
        self.assertEqual(startup.set_elevated_startup_enabled(True, platform="linux"), (False, startup.NON_WINDOWS_MESSAGE))


class VoiceConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.sm = WakeWordStateMachine(clock=lambda: self.now)
        self.action = {"type": "pc_control", "payload": {"command": "close_window"}}

    def test_classify(self):
        for yes in ("응", "예", "네 해줘", "실행해", "그래", "확인"):
            self.assertEqual(classify_confirmation(yes), "yes", yes)
        for no in ("아니", "취소", "그만", "안해", "아니 하지 마"):
            self.assertEqual(classify_confirmation(no), "no", no)
        self.assertIsNone(classify_confirmation("음 글쎄"))
        self.assertEqual(classify_confirmation("네 아니 취소"), "no")  # a cancel word always wins

    def test_yes_after_question_tts(self):
        self.sm.request_confirmation(self.action)
        self.sm.on_tts_start()
        self.assertEqual(self.sm.state, AssistantState.SPEAKING)
        self.now = 104.0
        self.sm.on_tts_end()
        self.assertEqual(self.sm.state, AssistantState.AWAITING_CONFIRMATION)
        self.now = 110.0  # 6s after the question ended, 10s after it was asked
        res = self.sm.answer_confirmation("네")
        self.assertEqual(res["action"], "confirmed")
        self.assertIs(res["pending"], self.action)
        self.assertIsNone(self.sm.pending_action)

    def test_cancel(self):
        self.sm.request_confirmation(self.action)
        res = self.sm.answer_confirmation("아니 취소해")
        self.assertEqual(res["action"], "cancelled")
        self.assertEqual(self.sm.state, AssistantState.IDLE)

    def test_unclear_keeps_waiting(self):
        self.sm.request_confirmation(self.action)
        res = self.sm.answer_confirmation("뭐라고?")
        self.assertEqual(res["reason"], "unclear_confirmation")
        self.assertEqual(self.sm.state, AssistantState.AWAITING_CONFIRMATION)

    def test_eight_second_timeout(self):
        self.sm.request_confirmation(self.action)
        self.now += CONFIRM_TIMEOUT_SECONDS
        res = self.sm.answer_confirmation("네")
        self.assertEqual(res["reason"], "no_pending_confirmation")
        self.assertEqual(self.sm.state, AssistantState.IDLE)
        self.assertIsNone(self.sm.pending_action)

    def test_reset_drops_pending(self):
        self.sm.request_confirmation(self.action)
        self.sm.reset()
        self.assertIsNone(self.sm.pending_action)
        self.assertEqual(self.sm.state, AssistantState.IDLE)


class PcCommandParsingTests(unittest.TestCase):
    def command(self, text):
        res = judge_pc_command(text)
        return res["actions"][0]["payload"] if res else None

    def test_safe_commands(self):
        cases = {
            "볼륨 올려줘": "volume_up",
            "소리 좀 줄여줘": "volume_down",
            "음소거 해줘": "volume_mute",
            "다음 곡 틀어줘": "media_next",
            "이전 노래": "media_prev",
            "일시정지": "media_play_pause",
            "아래로 스크롤해줘": "scroll_down",
            "위로 스크롤": "scroll_up",
            "바탕화면 보여줘": "show_desktop",
            "창 전환해줘": "switch_window",
            "이 창 최소화해줘": "minimize_window",
        }
        for text, command in cases.items():
            payload = self.command(text)
            self.assertIsNotNone(payload, text)
            self.assertEqual(payload["command"], command, text)
            self.assertFalse(payload["confirm"], text)

    def test_folders(self):
        self.assertEqual(self.command("다운로드 폴더 열어줘"), {"command": "open_folder", "confirm": False, "folder": "downloads"})
        self.assertEqual(self.command("문서 폴더 열어줘")["folder"], "documents")
        self.assertEqual(self.command("바탕화면 폴더 열어줘")["folder"], "desktop")

    def test_confirm_commands_ask_a_question(self):
        res = judge_pc_command("이 창 닫아줘")
        self.assertEqual(res["intent"], "pc_control")
        self.assertTrue(res["actions"][0]["payload"]["confirm"])
        self.assertIn("할까요", res["reply_text"])
        self.assertEqual(self.command("화면 잠가줘")["command"], "lock_screen")

    def test_type_text(self):
        self.assertEqual(self.command("안녕하세요라고 입력해줘")["text"], "안녕하세요")
        self.assertEqual(self.command("회의 시작이라고 써줘")["text"], "회의 시작")
        self.assertEqual(self.command("'오늘 점심 메뉴'라고 타이핑해줘")["text"], "오늘 점심 메뉴")
        self.assertEqual(self.command("아이라고 입력해")["text"], "아이")

    def test_other_commands_untouched(self):
        for text in ("유튜브 켜줘", "메모장 열어줘", "10분 타이머 맞춰줘", "커피 4500원 지출 기록해줘", "오늘 날씨 어때"):
            self.assertIsNone(judge_pc_command(text), text)

    def test_every_engine_uses_the_parser_and_llm_cannot_inject(self):
        with mock.patch("backend.judgment_engine.judge_with_gemini") as gemini:
            res = judge_utterance("볼륨 올려줘", engine="gemini", gemini_api_key="k")
        gemini.assert_not_called()
        self.assertEqual(res["actions"][0]["type"], "pc_control")
        parsed = {"intent": "question", "actions": [{"type": "pc_control", "payload": {"command": "lock_screen"}}]}
        self.assertEqual(_normalize_llm_result(parsed, "x", "gemini")["actions"], [])


class StopSpeakingTests(unittest.TestCase):
    def tearDown(self):
        native_voice._stop_event.clear()
        native_voice._playback.update(alias=None, send=None, proc=None)

    def test_stops_mci_playback(self):
        send = mock.Mock(return_value=0)
        native_voice._playback.update(alias="ys_tts_1", send=send)
        self.assertTrue(native_voice.stop_speaking())
        send.assert_called_once_with("stop ys_tts_1", None, 0, None)

    def test_kills_sapi_process(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        native_voice._playback["proc"] = proc
        self.assertTrue(native_voice.stop_speaking())
        proc.terminate.assert_called_once()

    def test_nothing_playing(self):
        self.assertFalse(native_voice.stop_speaking())

    def test_new_reply_clears_previous_stop(self):
        events = []
        native_voice.stop_speaking()
        used = native_voice.speak_text_blocking(
            "다음 답변", voice="system", on_end=lambda: events.append("end2"),
            speak_system=lambda text: events.append("system2"),
        )
        self.assertEqual(used, "system")  # a new reply clears the previous stop
        self.assertIn("end2", events)

    def test_stop_during_neural_playback_skips_fallback(self):
        events = []

        def play(_path):
            native_voice.stop_speaking()
            return False

        with mock.patch.object(native_voice, "_remove_quietly"), mock.patch.object(native_voice, "cleanup_stale_tts_files"):
            used = native_voice.speak_text_blocking(
                "긴 답변입니다", voice="sunhi", on_end=lambda: events.append("end"),
                synthesize=lambda *a: "fake.mp3", play=play, speak_system=lambda t: events.append("system"),
            )
        self.assertEqual(used, "stopped")
        self.assertEqual(events, ["end"])

    def test_mci_play_registers_alias_and_honours_stop(self):
        sent = []

        def mci(cmd, *_):
            sent.append(cmd.split()[0])
            if cmd.startswith("play"):
                self.assertIsNotNone(native_voice._playback["alias"])
            return 0

        self.assertTrue(native_voice.play_mp3_blocking("a.mp3", platform_name="Windows", mci=mci))
        self.assertEqual(sent, ["open", "play", "close"])
        self.assertIsNone(native_voice._playback["alias"])
        native_voice._stop_event.set()
        self.assertFalse(native_voice.play_mp3_blocking("a.mp3", platform_name="Windows", mci=mci))
        self.assertEqual(sent, ["open", "play", "close"])  # nothing opened after a stop


class TestFocusRestore(unittest.TestCase):
    def test_foreground_command_restores_target_hwnd_before_input(self):
        events = []

        class RecordingSender(FakeSender):
            def wheel(self, delta):
                events.append(("wheel", delta))
                super().wheel(delta)

        res = pc_control.run_pc_command(
            "scroll_down",
            sender=RecordingSender(),
            elevation=lambda: (False, False),
            target_hwnd=4242,
            restore_focus=lambda hwnd: events.append(("focus", hwnd)) or True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(events[0], ("focus", 4242))
        self.assertEqual(events[1][0], "wheel")

    def test_non_foreground_command_skips_focus_restore(self):
        restored = []
        res = pc_control.run_pc_command(
            "volume_up",
            sender=FakeSender(),
            elevation=lambda: (False, False),
            target_hwnd=4242,
            restore_focus=lambda hwnd: restored.append(hwnd) or True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(restored, [])

    def test_focus_helpers_safe_off_windows(self):
        self.assertEqual(pc_control.get_foreground_window(platform="linux"), 0)
        self.assertFalse(pc_control.restore_foreground_window(4242, platform="linux"))


if __name__ == "__main__":
    unittest.main()
