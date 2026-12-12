import json
import logging
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import startup  # noqa: E402
from backend.app_logging import log_file_path, redact_secrets, setup_app_logger  # noqa: E402
from backend.startup import (  # noqa: E402
    NON_WINDOWS_MESSAGE,
    RUN_KEY_PATH,
    STARTUP_VALUE_NAME,
    build_startup_command,
    get_startup_command,
    is_startup_enabled,
    set_startup_enabled,
)
from local_app import APP_VERSION, create_server  # noqa: E402


class FakeKey:
    def __init__(self, reg, path):
        self.reg = reg
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWinreg:
    """Minimal winreg stand-in: HKCU only, REG_SZ values."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self, fail_writes=False):
        self.keys = {}
        self.fail_writes = fail_writes
        self.calls = []

    def OpenKey(self, root, path, reserved=0, access=0):
        if (root, path) not in self.keys:
            raise FileNotFoundError(path)
        return FakeKey(self, (root, path))

    def CreateKeyEx(self, root, path, reserved=0, access=0):
        self.keys.setdefault((root, path), {})
        return FakeKey(self, (root, path))

    def QueryValueEx(self, key, name):
        values = self.keys[key.path]
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        if self.fail_writes:
            raise PermissionError("access denied")
        self.calls.append(("set", key.path, name, value))
        self.keys[key.path][name] = value

    def DeleteValue(self, key, name):
        values = self.keys[key.path]
        if name not in values:
            raise FileNotFoundError(name)
        self.calls.append(("delete", key.path, name))
        del values[name]


class TestStartupCommand(unittest.TestCase):
    def test_frozen_exe_is_quoted(self):
        cmd = build_startup_command(frozen=True, executable=r"C:\Program Files\YS AI\VoiceAIAssistant.exe")
        self.assertEqual(cmd, r'"C:\Program Files\YS AI\VoiceAIAssistant.exe"')

    def test_source_run_quotes_interpreter_and_script(self):
        cmd = build_startup_command(
            frozen=False,
            executable=r"C:\Python 3.12\pythonw.exe",
            script_path=Path(r"C:\Users\me\My Apps\YS_AI\jarvis_overlay.py"),
        )
        self.assertEqual(cmd, r'"C:\Python 3.12\pythonw.exe" "C:\Users\me\My Apps\YS_AI\jarvis_overlay.py"')

    def test_default_script_is_overlay(self):
        self.assertEqual(startup.default_script_path().name, "jarvis_overlay.py")
        self.assertIn("jarvis_overlay.py", build_startup_command(frozen=False, executable="python"))


class TestStartupRegistry(unittest.TestCase):
    def setUp(self):
        self.reg = FakeWinreg()

    def test_enable_query_disable_and_double_disable(self):
        self.assertFalse(is_startup_enabled(platform="win32", reg=self.reg))

        ok, msg = set_startup_enabled(True, '"C:\\app.exe"', platform="win32", reg=self.reg)
        self.assertTrue(ok, msg)
        self.assertTrue(is_startup_enabled(platform="win32", reg=self.reg))
        self.assertEqual(get_startup_command(platform="win32", reg=self.reg), '"C:\\app.exe"')
        self.assertEqual(self.reg.calls[0], ("set", ("HKCU", RUN_KEY_PATH), STARTUP_VALUE_NAME, '"C:\\app.exe"'))

        ok, msg = set_startup_enabled(False, platform="win32", reg=self.reg)
        self.assertTrue(ok, msg)
        self.assertFalse(is_startup_enabled(platform="win32", reg=self.reg))

        # Already removed -> still success, no exception.
        ok, msg = set_startup_enabled(False, platform="win32", reg=self.reg)
        self.assertTrue(ok, msg)

    def test_disable_when_run_key_missing(self):
        ok, _ = set_startup_enabled(False, platform="win32", reg=FakeWinreg())
        self.assertTrue(ok)

    def test_write_failure_is_reported_not_raised(self):
        ok, msg = set_startup_enabled(True, "x", platform="win32", reg=FakeWinreg(fail_writes=True))
        self.assertFalse(ok)
        self.assertIn("access denied", msg)

    def test_non_windows_fallback(self):
        ok, msg = set_startup_enabled(True, "x", platform="linux", reg=self.reg)
        self.assertEqual((ok, msg), (False, NON_WINDOWS_MESSAGE))
        self.assertFalse(is_startup_enabled(platform="linux", reg=self.reg))
        self.assertIsNone(get_startup_command(platform="darwin"))
        self.assertEqual(self.reg.calls, [])

    def test_module_never_imports_winreg_at_import_time(self):
        source = (ROOT / "backend" / "startup.py").read_text(encoding="utf-8")
        self.assertNotIn("\nimport winreg", source)


class TestAppLogger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.name = f"ys_ai_test_{id(self)}"

    def tearDown(self):
        logger = logging.getLogger(self.name)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        self.tmp.cleanup()

    def _read(self):
        return log_file_path(self.tmp.name).read_text(encoding="utf-8")

    def test_creates_utf8_log_file(self):
        logger = setup_app_logger(self.tmp.name, name=self.name)
        logger.info("호출어 대기를 시작합니다")
        for handler in logger.handlers:
            handler.flush()
        path = log_file_path(self.tmp.name)
        self.assertEqual(path, Path(self.tmp.name) / "logs" / "app.log")
        text = self._read()
        self.assertIn("[INFO]", text)
        self.assertIn("호출어 대기를 시작합니다", text)

    def test_no_duplicate_handlers(self):
        for _ in range(3):
            logger = setup_app_logger(self.tmp.name, name=self.name)
        self.assertEqual(len(logger.handlers), 1)
        logger.warning("한 번만")
        logger.handlers[0].flush()
        self.assertEqual(self._read().count("한 번만"), 1)

    def test_rotation(self):
        logger = setup_app_logger(self.tmp.name, name=self.name, max_bytes=300, backup_count=3)
        for i in range(60):
            logger.info("회전 테스트 메시지 %03d", i)
        logger.handlers[0].flush()
        logs = sorted(p.name for p in (Path(self.tmp.name) / "logs").iterdir())
        self.assertIn("app.log", logs)
        self.assertIn("app.log.1", logs)
        self.assertLessEqual(len(logs), 4)  # app.log + 3 backups

    def test_api_keys_are_never_written(self):
        logger = setup_app_logger(self.tmp.name, name=self.name)
        gemini = "AIza" + "S" * 35
        groq = "gsk_" + "a" * 40
        logger.error("config: %s", json.dumps({"geminiApiKey": gemini, "groqApiKey": groq}))
        logger.error("request failed: https://x/y?key=%s", gemini)
        try:
            raise RuntimeError(f"bad token {groq}")
        except RuntimeError:
            logger.exception("exception with secret")
        logger.handlers[0].flush()
        text = self._read()
        self.assertNotIn(gemini, text)
        self.assertNotIn(groq, text)
        self.assertIn("geminiApiKey", text)
        self.assertIn("RuntimeError", text)

    def test_redact_helper(self):
        self.assertEqual(redact_secrets("plain message 4500원"), "plain message 4500원")
        self.assertNotIn("secret123456", redact_secrets("api_key=secret123456"))


class TestVersion(unittest.TestCase):
    def test_package_json_matches_app_version(self):
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(APP_VERSION, package["version"])

    def test_changelog_has_release_entry(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## [1.0.0]", changelog)
        self.assertIn(f"## [{APP_VERSION}]", changelog)

    def test_spec_bundles_new_modules(self):
        spec = (ROOT / "voice_assistant.spec").read_text(encoding="utf-8")
        for module in ("backend.startup", "backend.app_logging", "backend.wake_word", "backend.desktop_actions"):
            self.assertIn(f'"{module}"', spec)

    def test_health_reports_version(self):
        tmp = tempfile.TemporaryDirectory()
        server = create_server("127.0.0.1", 0, base_dir=Path(tmp.name))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.timer_manager.cancel_all()
            server.server_close()
            tmp.cleanup()
        self.assertEqual(health["version"], APP_VERSION)
        self.assertTrue(health["ok"])


if __name__ == "__main__":
    unittest.main()
