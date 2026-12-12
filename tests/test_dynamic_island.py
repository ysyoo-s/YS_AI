"""Caption bar, persona / call mode / Qwen3 overlay UI, hotkey fallback and version sync
(plan: ys_ai_openjavis_unified_plan.md, PR 3). Offscreen Qt, no microphone, no audio."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.hud_config import THEME_PRESETS  # noqa: E402
from backend.native_voice import TTS_VOICES  # noqa: E402
from backend.personas import PERSONA_SETTING_KEY, PERSONAS  # noqa: E402

HAS_QT = importlib.util.find_spec("PySide6") is not None


class TestWithoutQt(unittest.TestCase):
    def test_personas_point_at_real_voices_and_themes(self):
        for persona in PERSONAS.values():
            self.assertIn(persona["voice"], TTS_VOICES)
            self.assertIn(persona["themePreset"], THEME_PRESETS)

    def test_version_has_one_source(self):
        for name in ("jarvis_overlay.py", "local_app.py"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("from backend import APP_VERSION", source)
            self.assertNotIn("APP_VERSION =", source)

    def test_spec_bundles_personas(self):
        self.assertIn('"backend.personas"', (ROOT / "voice_assistant.spec").read_text(encoding="utf-8"))


class FakeRecorder:
    def __init__(self):
        self.is_recording = False
        self.stops = 0

    def start(self):
        self.is_recording = True

    def stop(self):
        self.stops += 1
        self.is_recording = False


class FakeUser32:
    def __init__(self, taken):
        self.taken = taken

    def RegisterHotKey(self, _hwnd, _id, _mods, vk):  # noqa: N802 - Win32 name
        return vk not in self.taken

    def UnregisterHotKey(self, *_args):  # noqa: N802 - Win32 name
        return True


@unittest.skipUnless(HAS_QT, "PySide6 not installed")
class TestOverlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        import jarvis_overlay

        cls.ov = jarvis_overlay

    def make_overlay(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.spoken = []
        patches = {
            "DATA_ROOT": Path(tmp.name),
            "CONFIG_PATH": Path(tmp.name) / "data" / "config.json",
            "speak_text_async": lambda text, **_kw: self.spoken.append(text),
            "get_foreground_window": lambda: 0,
            "is_startup_enabled": lambda: False,
            "is_elevated_startup_enabled": lambda: False,
        }
        for name, value in patches.items():
            patcher = mock.patch.object(self.ov, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Never take the real global hotkeys of the machine running the tests.
        patcher = mock.patch.object(self.ov.GlobalHotkeyManager, "register_all", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.ov.JarvisOverlayApp, "_build_recorder", lambda _self: FakeRecorder())
        patcher.start()
        self.addCleanup(patcher.stop)
        overlay = self.ov.JarvisOverlayApp()

        def close():
            for timer in (overlay.timer, overlay.wake_timer, overlay.settings_sync_timer):
                timer.stop()
            overlay.wake_sm.call_mode = False
            overlay.config["wakeWordEnabled"] = False
            overlay.island.hide()
            overlay.drawer.hide()

        self.addCleanup(close)
        return overlay

    # --- hotkey ---

    def register(self, *taken):
        manager = self.ov.GlobalHotkeyManager(mock.Mock(), user32=FakeUser32(taken), platform="win32")
        return manager, manager.register_all()

    def test_hotkey_falls_back_to_j(self):
        manager, failed = self.register(self.ov.VK_SPACE)
        self.assertEqual(failed, [])
        self.assertEqual(manager.labels[self.ov.HOTKEY_LISTEN], "Ctrl+Alt+J")
        self.assertTrue(manager.handle_message(self.ov.WM_HOTKEY, self.ov.HOTKEY_LISTEN))
        manager.on_hotkey.assert_called_once_with(self.ov.HOTKEY_LISTEN)

    def test_hotkey_first_choice_and_total_failure(self):
        manager, failed = self.register()
        self.assertEqual((failed, manager.labels[self.ov.HOTKEY_LISTEN]), ([], "Ctrl+Alt+Space"))
        _, failed = self.register(self.ov.VK_SPACE, self.ov.VK_J)
        self.assertEqual(failed, ["Ctrl+Alt+Space"])

    # --- caption bar ---

    def test_island_shows_one_line_then_fades(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        with mock.patch.object(self.ov, "ISLAND_VISIBLE_MS", 40), mock.patch.object(self.ov, "ISLAND_FADE_MS", 40):
            island = self.ov.DynamicIslandBar()
        self.assertTrue(island.windowFlags() & Qt.WindowTransparentForInput)
        island.show_text("  ")
        self.assertFalse(island.isVisible())
        island.show_text("첫 줄\n<b>둘째</b> 줄")
        self.assertEqual(island.label.text(), "첫 줄 <b>둘째</b> 줄")
        self.assertTrue(island.isVisible())
        island.show_text("긴 문장 " * 100)
        self.assertLessEqual(island.width(), self.ov.ISLAND_MAX_WIDTH)
        self.assertTrue(island.label.text().endswith("…"))
        QTest.qWait(400)
        self.assertFalse(island.isVisible())
        island.show_text("다시")
        self.assertEqual(island.windowOpacity(), 1.0)

    def test_island_shows_reply_even_with_tts_off(self):
        overlay = self.make_overlay()
        overlay.config["ttsEnabled"] = False
        self.assertFalse(overlay._speak("답변입니다"))
        self.assertEqual(overlay.island.label.text(), "답변입니다")

    # --- call mode ---

    def test_call_mode_listens_and_ends_by_voice(self):
        overlay = self.make_overlay()
        overlay.run_judgment = mock.Mock()
        overlay._start_wake_listen()
        self.assertFalse(overlay.recorder.is_recording)  # wake word off, no call

        overlay._set_call_mode(True)
        overlay._start_wake_listen()
        self.assertTrue(overlay.recorder.is_recording)
        self.assertEqual(overlay.mode, "listening")
        self.assertEqual(overlay.drawer.wake_pill.text(), "통화 중")

        overlay._on_transcript_ready("오늘 지출 얼마야")
        overlay.run_judgment.assert_called_once_with("오늘 지출 얼마야")
        overlay.wake_sm.finish_processing(has_tts=False)
        overlay._on_transcript_ready("대화 끝")
        self.assertFalse(overlay.wake_sm.call_mode)
        overlay._on_transcript_ready("옆 사람 말")  # overheard after hanging up
        overlay.run_judgment.assert_called_once()

    def test_call_survives_settings_change_and_is_not_saved(self):
        overlay = self.make_overlay()
        overlay._set_call_mode(True)
        overlay._set_wake_enabled(True)
        overlay._set_wake_enabled(False)
        self.assertTrue(overlay.wake_sm.call_mode)
        self.assertNotIn("call", self.ov.CONFIG_PATH.read_text(encoding="utf-8").lower())

    def test_end_phrase_after_orb_click(self):
        overlay = self.make_overlay()
        overlay.run_judgment = mock.Mock()
        overlay._set_call_mode(True)
        overlay._listen_source = "manual"
        overlay._on_transcript_ready("통화 종료")
        self.assertFalse(overlay.wake_sm.call_mode)
        overlay.run_judgment.assert_not_called()

    def test_call_uses_recorder_instead_of_offline_listener(self):
        overlay = self.make_overlay()
        overlay._uses_offline_engine = lambda: True
        overlay._ensure_offline_listener = mock.Mock()
        overlay._set_call_mode(True)
        overlay._start_wake_listen()
        self.assertTrue(overlay.recorder.is_recording)
        overlay._ensure_offline_listener.assert_not_called()

    # --- persona and settings ---

    def test_persona_switches_voice_theme_and_prompt(self):
        overlay = self.make_overlay()
        overlay._set_persona("friday")
        self.assertEqual(overlay.storage.get_setting(PERSONA_SETTING_KEY), "friday")
        self.assertEqual(overlay.config["ttsVoice"], "sunhi")
        self.assertEqual(overlay.storage.get_hud_profile()["theme"]["preset"], "stark_gold")
        self.assertIn("#FFC247", overlay.drawer.container.styleSheet())

        with mock.patch.object(self.ov, "judge_utterance", side_effect=ValueError("stop")) as judge, \
                mock.patch.object(self.ov.threading, "Thread", side_effect=lambda target, daemon: mock.Mock(start=target)):
            overlay.run_judgment("안녕")
        self.assertEqual(judge.call_args.kwargs["persona"], "friday")

    def test_persona_menu_marks_current(self):
        from PySide6.QtWidgets import QMenu

        overlay = self.make_overlay()
        overlay._set_persona("coach")
        menu = QMenu()
        sub = overlay._add_persona_menu(menu)
        sub.aboutToShow.emit()
        self.assertEqual([a.data() for a in sub.actions() if a.isChecked()], ["coach"])

    def test_settings_dialog(self):
        with mock.patch.object(self.ov, "list_input_devices", return_value=[]):
            dlg = self.ov.SettingsDialog({"ttsVoice": "qwen3"}, persona="jarvis")
        self.assertEqual(dlg.get_values()["ttsVoice"], "qwen3")  # opening it changes nothing
        dlg.qwen3_url_input.setText(" http://127.0.0.1:9090/tts ")
        self.assertEqual(dlg.get_values()["qwen3TtsUrl"], "http://127.0.0.1:9090/tts")
        dlg.persona_combo.setCurrentIndex(dlg.persona_combo.findData("friday"))
        self.assertEqual(dlg.get_values()["ttsVoice"], "sunhi")
        self.assertEqual(dlg.get_hud_values()["theme"]["preset"], "stark_gold")
        self.assertFalse(dlg.call_check.isChecked())


if __name__ == "__main__":
    unittest.main()
