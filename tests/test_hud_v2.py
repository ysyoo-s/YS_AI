"""HUD v2 PR A: Groq headers/fallback, DB migrations, theme/widget validation, HUD APIs."""

import builtins
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import hud_config, native_voice  # noqa: E402
from backend.storage import SCHEMA_VERSION, LocalStorage  # noqa: E402
from local_app import create_server  # noqa: E402


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestGroqWhisper(unittest.TestCase):
    def test_headers_and_stripped_key(self):
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return FakeResponse({"text": " 안녕하세요 "})

        with mock.patch.object(native_voice.urllib.request, "urlopen", fake_urlopen):
            text = native_voice.transcribe_with_groq_whisper(b"wav", "  gsk_test_key\n")
        self.assertEqual(text, "안녕하세요")
        headers = captured["headers"]
        self.assertEqual(headers["authorization"], "Bearer gsk_test_key")
        self.assertEqual(headers["user-agent"], "YS-AI/1.1")
        self.assertEqual(headers["accept"], "application/json")

    def test_falls_back_to_google_when_groq_fails(self):
        def groq_403(*_a, **_k):
            raise urllib.error.HTTPError("https://api.groq.com", 403, "Forbidden", {}, None)

        with mock.patch.object(native_voice, "transcribe_with_groq_whisper", groq_403), \
                mock.patch.object(native_voice, "transcribe_with_google", return_value="구글 결과") as google:
            text = native_voice.transcribe_pcm(b"\x00\x00" * 4000, 16000, "gsk_key")
        self.assertEqual(text, "구글 결과")
        google.assert_called_once()

    def test_uses_groq_when_it_works_and_google_without_key(self):
        with mock.patch.object(native_voice, "transcribe_with_groq_whisper", return_value="그록") as groq, \
                mock.patch.object(native_voice, "transcribe_with_google", return_value="구글") as google:
            self.assertEqual(native_voice.transcribe_pcm(b"\x00\x00", 16000, "gsk_key"), "그록")
            google.assert_not_called()
            self.assertEqual(native_voice.transcribe_pcm(b"\x00\x00", 16000, "   "), "구글")
        groq.assert_called_once()


class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _user_version(self, db):
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]

    def test_unversioned_v1_database_keeps_its_rows(self):
        # An assistant.db written before versioning: v1 tables, user_version 0.
        db = self.base / "data" / "assistant.db"
        db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript(
                """
                CREATE TABLE judgments (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
                    engine TEXT NOT NULL, transcript TEXT NOT NULL, intent TEXT NOT NULL, urgency TEXT NOT NULL,
                    confidence REAL NOT NULL, summary TEXT NOT NULL, payload_json TEXT NOT NULL);
                CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
                INSERT INTO judgments VALUES (NULL, 't', 'local', '안녕', 'question', 'normal', 0.9, 's', '{"transcript": "안녕"}');
                INSERT INTO settings VALUES ('ttsVoice', '"sunhi"', 'now');
                """
            )
        self.assertEqual(self._user_version(db), 0)

        storage = LocalStorage(self.base)
        self.assertEqual(self._user_version(db), SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 2)
        self.assertEqual(storage.list_history()[0]["transcript"], "안녕")
        self.assertEqual(storage.get_setting("ttsVoice"), "sunhi")
        self.assertIsNone(storage.get_hud_profile())

    def test_reopening_is_idempotent(self):
        first = LocalStorage(self.base)
        first.save_judgment({"transcript": "하나", "summary": "s"})
        first.set_setting("k", 1)
        first.save_hud_profile({"avatarMode": "3d_holo"})
        for _ in range(3):
            again = LocalStorage(self.base)
        self.assertEqual(self._user_version(again.db_path), SCHEMA_VERSION)
        self.assertEqual(len(again.list_history()), 1)
        self.assertEqual(again.get_setting("k"), 1)
        self.assertEqual(again.get_hud_profile(), {"avatarMode": "3d_holo"})

    def test_hud_profile_upsert(self):
        storage = LocalStorage(self.base)
        storage.save_hud_profile({"a": 1})
        storage.save_hud_profile({"a": 2})
        self.assertEqual(storage.get_hud_profile(), {"a": 2})


class TestThemeAndWidgets(unittest.TestCase):
    def test_presets_are_valid(self):
        self.assertEqual(set(hud_config.THEME_PRESETS), {"cyber_cyan", "stark_gold", "emerald", "obsidian"})
        for name in hud_config.THEME_PRESETS:
            theme = hud_config.validate_theme({"preset": name})
            self.assertEqual(theme["preset"], name)

    def test_override_tokens(self):
        theme = hud_config.validate_theme({"preset": "emerald", "accent": "#ff00aa", "opacity": 0.5})
        self.assertEqual(theme["accent"], "#FF00AA")
        self.assertEqual(theme["opacity"], 0.5)
        self.assertEqual(theme["bg"], hud_config.THEME_PRESETS["emerald"]["bg"])

    def test_rejects_bad_colors_and_opacity(self):
        for bad in ({"accent": "red; drop"}, {"accent": "#zzz"}, {"bg": "#12345"}, {"text": 123},
                    {"opacity": 5.0}, {"opacity": -1}, {"opacity": 0.39}, {"opacity": True},
                    {"preset": "neon"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hud_config.validate_theme(bad)

    def test_widget_order_and_missing_types(self):
        widgets = hud_config.validate_widgets([
            {"type": "recent_expenses", "enabled": True, "order": 2},
            {"type": "clock", "enabled": False, "order": 1},
        ])
        self.assertEqual([w["type"] for w in widgets], ["clock", "recent_expenses", "system_stats", "quick_buttons"])
        self.assertEqual([w["order"] for w in widgets], [0, 1, 2, 3])
        self.assertEqual([w["enabled"] for w in widgets], [False, True, False, False])

    def test_rejects_unknown_or_duplicate_widgets(self):
        for bad in ([{"type": "weather"}], [{"type": "clock"}, {"type": "clock"}], "clock", [{"type": "clock", "order": "1"}]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hud_config.validate_widgets(bad)

    def test_load_falls_back_on_broken_profile(self):
        self.assertEqual(hud_config.load_hud_config(None), hud_config.default_hud_config())
        self.assertEqual(hud_config.load_hud_config({"avatarMode": "vr"}), hud_config.default_hud_config())

    def test_system_stats_without_psutil(self):
        real_import = builtins.__import__

        def no_psutil(name, *args, **kwargs):
            if name == "psutil":
                raise ImportError("no psutil")
            return real_import(name, *args, **kwargs)

        with mock.patch.dict(sys.modules, {"psutil": None}), mock.patch.object(builtins, "__import__", no_psutil):
            stats = hud_config.get_system_stats()
        self.assertEqual(stats, {"available": False, "cpuPercent": None, "ramPercent": None, "batteryPercent": None})


class TestHudApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = create_server("127.0.0.1", 0, base_dir=Path(cls.tmp.name))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.timer_manager.cancel_all()
        cls.server.server_close()
        cls.tmp.cleanup()

    def _call(self, path, body=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"},
                                     method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_config_roundtrip(self):
        status, data = self._call("/api/hud/config")
        self.assertEqual(status, 200)
        self.assertEqual(data, hud_config.default_hud_config())

        body = {"theme": {"preset": "stark_gold", "accent": "#123abc"}, "avatarMode": "3d_holo",
                "widgets": [{"type": "system_stats", "enabled": True}]}
        status, saved = self._call("/api/hud/config", body)
        self.assertEqual(status, 200)
        self.assertEqual(saved["theme"]["accent"], "#123ABC")
        self.assertEqual(saved["widgets"][0]["type"], "system_stats")

        status, data = self._call("/api/hud/config")
        self.assertEqual(data, saved)

    def test_invalid_config_is_rejected_and_not_saved(self):
        before = self._call("/api/hud/config")[1]
        for bad in ({"theme": {"accent": "red; drop"}}, {"theme": {"opacity": 5.0}}, {"avatarMode": "vr"}, [1, 2]):
            with self.subTest(bad=bad):
                status, data = self._call("/api/hud/config", bad)
                self.assertEqual(status, 400)
                self.assertIn("error", data)
        status, data = self._call("/api/hud/config", b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(self._call("/api/hud/config")[1], before)

    def test_system_stats(self):
        status, data = self._call("/api/system/stats")
        self.assertEqual(status, 200)
        self.assertEqual(set(data), {"available", "cpuPercent", "ramPercent", "batteryPercent"})


class TestBuildConfig(unittest.TestCase):
    def test_psutil_and_hud_config_are_bundled(self):
        self.assertIn("psutil>=6.0", (ROOT / "requirements-build.txt").read_text(encoding="utf-8"))
        spec = (ROOT / "voice_assistant.spec").read_text(encoding="utf-8")
        self.assertIn('"backend.hud_config"', spec)
        self.assertIn('"psutil"', spec)


if __name__ == "__main__":
    unittest.main()
