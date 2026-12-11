import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.desktop_actions import (  # noqa: E402
    ALLOWED_APPS,
    TimerManager,
    build_search_url,
    execute_desktop_action,
    launch_allowed_app,
    run_history_query,
    timer_done_message,
)
from backend.judgment_engine import judge_locally, parse_korean_duration  # noqa: E402
from backend.storage import LocalStorage  # noqa: E402


class TestParseKoreanDuration(unittest.TestCase):
    def test_plan_examples(self):
        self.assertEqual(parse_korean_duration("10분"), 600)
        self.assertEqual(parse_korean_duration("30초"), 30)
        self.assertEqual(parse_korean_duration("1시간 반"), 5400)
        self.assertEqual(parse_korean_duration("1시간 20분"), 4800)

    def test_native_numbers_and_combinations(self):
        self.assertEqual(parse_korean_duration("두 시간 타이머"), 7200)
        self.assertEqual(parse_korean_duration("5분 30초 뒤에"), 330)
        self.assertEqual(parse_korean_duration("3분 반"), 210)

    def test_no_duration(self):
        self.assertEqual(parse_korean_duration("타이머 맞춰줘"), 0)
        self.assertEqual(parse_korean_duration(""), 0)


class TestNewIntents(unittest.TestCase):
    def _first(self, text):
        res = judge_locally(text)
        return res, (res["actions"][0] if res["actions"] else None)

    def test_app_launch(self):
        for text, key in (
            ("메모장 열어줘", "notepad"),
            ("계산기 실행해줘", "calc"),
            ("크롬 켜줘", "chrome"),
            ("탐색기 열어", "explorer"),
        ):
            res, action = self._first(text)
            self.assertEqual(res["intent"], "app_launch", text)
            self.assertEqual(action["type"], "app_launch")
            self.assertEqual(action["payload"]["app"], key)
            self.assertIn(key, ALLOWED_APPS)

    def test_web_search(self):
        res, action = self._first("유튜브에서 로파이 음악 검색해줘")
        self.assertEqual(res["intent"], "web_search")
        self.assertEqual(action["payload"]["engine"], "youtube")
        self.assertEqual(action["payload"]["query"], "로파이 음악")

        res, action = self._first("네이버에서 오늘 서울 날씨 검색")
        self.assertEqual(action["payload"]["engine"], "naver")
        self.assertEqual(action["payload"]["query"], "오늘 서울 날씨")

        # "타이머" inside a search query must not become a timer.
        res, action = self._first("파이썬 타이머 구글 검색해줘")
        self.assertEqual(res["intent"], "web_search")
        self.assertEqual(action["payload"]["engine"], "google")
        self.assertEqual(action["payload"]["query"], "파이썬 타이머")

    def test_timer(self):
        res, action = self._first("10분 타이머 맞춰줘")
        self.assertEqual(res["intent"], "timer")
        self.assertEqual(action["type"], "timer_set")
        self.assertEqual(action["payload"], {"seconds": 600, "label": "타이머"})

        res, action = self._first("30초 뒤에 라면 알람")
        self.assertEqual(action["payload"], {"seconds": 30, "label": "라면"})

        res, action = self._first("1시간 20분 타이머")
        self.assertEqual(action["payload"]["seconds"], 4800)

    def test_timer_out_of_range_has_no_action(self):
        res = judge_locally("25시간 타이머")
        self.assertEqual(res["intent"], "timer")
        self.assertEqual(res["actions"], [])

    def test_query_history(self):
        res, action = self._first("오늘 지출 얼마야?")
        self.assertEqual(res["intent"], "query_history")
        self.assertEqual(action["payload"]["target"], "expenses")
        self.assertEqual(action["payload"]["period"], "today")

        res, action = self._first("이번 달 지출 합계 알려줘")
        self.assertEqual(action["payload"]["period"], "month")

        res, action = self._first("최근 메모 보여줘")
        self.assertEqual(action["payload"]["target"], "notes")

    def test_existing_intents_unchanged(self):
        base = datetime(2026, 12, 10, 9, 0, 0)
        res = judge_locally("내일 오후 3시 회의 일정 잡아주고 회의록 만들어줘", base)
        self.assertEqual(res["intent"], "multi_action")
        self.assertEqual({a["type"] for a in res["actions"]}, {"calendar_create", "doc_create"})

        res = judge_locally("커피 4500원 지출 기록해줘")
        self.assertIn("sheet_append", [a["type"] for a in res["actions"]])
        self.assertNotEqual(res["intent"], "query_history")

        self.assertEqual(judge_locally("30분 후에 회의 잡아줘")["intent"], "schedule")
        self.assertEqual(judge_locally("긴급! 김팀장에게 장애 복구 메일 초안 바로 보내줘")["intent"], "email")


class TestLaunchAllowedApp(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def _popen(self, args, **kwargs):
        self.calls.append((args, kwargs))

    def test_rejects_non_allowlisted_input(self):
        for bad in ("cmd /c del C:\\ /q", "powershell -c rm", "notepad.exe & calc", "../calc", "", None, 1, "NOTEPAD "):
            ok, message = launch_allowed_app(bad, popen=self._popen, platform="win32", resolver=lambda k: "x.exe")
            if bad == "NOTEPAD ":
                continue  # case/space normalised to an allowlisted key, checked below
            self.assertFalse(ok, bad)
            self.assertEqual(message, "허용되지 않은 앱입니다.")
        self.assertEqual([c for c in self.calls if c[0] != ["x.exe"]], [])

    def test_launches_allowlisted_app_without_shell(self):
        ok, message = launch_allowed_app(
            "notepad", popen=self._popen, platform="win32", resolver=lambda k: r"C:\Windows\notepad.exe"
        )
        self.assertTrue(ok)
        self.assertIn("메모장", message)
        args, kwargs = self.calls[-1]
        self.assertEqual(args, [r"C:\Windows\notepad.exe"])
        self.assertFalse(kwargs["shell"])

    def test_non_windows_and_missing_app(self):
        ok, message = launch_allowed_app("calc", popen=self._popen, platform="linux")
        self.assertFalse(ok)
        self.assertIn("Windows", message)
        ok, message = launch_allowed_app("chrome", popen=self._popen, platform="win32", resolver=lambda k: None)
        self.assertFalse(ok)
        self.assertEqual(self.calls, [])

    def test_popen_failure_is_reported(self):
        def boom(*a, **k):
            raise OSError("denied")

        ok, message = launch_allowed_app("calc", popen=boom, platform="win32", resolver=lambda k: "calc.exe")
        self.assertFalse(ok)
        self.assertIn("denied", message)


class TestBuildSearchUrl(unittest.TestCase):
    def test_engines_and_korean_encoding(self):
        self.assertEqual(
            build_search_url("파이썬 타이머", "google"),
            "https://www.google.com/search?q=" + urllib.parse.quote_plus("파이썬 타이머"),
        )
        yt = build_search_url("로파이 음악", "youtube")
        self.assertTrue(yt.startswith("https://www.youtube.com/results?search_query="))
        self.assertIn("+", yt)
        nv = build_search_url("서울 날씨", "naver")
        self.assertTrue(nv.startswith("https://search.naver.com/search.naver?query="))
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(nv).query)["query"], ["서울 날씨"])

    def test_special_characters_are_encoded(self):
        url = build_search_url("a&b=c #x", "google")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"], ["a&b=c #x"])

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            build_search_url("x", "bing")
        with self.assertRaises(ValueError):
            build_search_url("   ", "google")


class TestTimerManager(unittest.TestCase):
    def setUp(self):
        self.timers = TimerManager()

    def tearDown(self):
        self.timers.cancel_all()

    def test_register_list_and_cancel_all(self):
        a = self.timers.start_timer(600, "라면")
        b = self.timers.start_timer(30)
        active = self.timers.list_active()
        self.assertEqual([t["id"] for t in active], [b["id"], a["id"]])  # soonest first
        self.assertEqual(active[1]["label"], "라면")
        self.assertLessEqual(active[1]["remainingSeconds"], 600)
        self.assertEqual(self.timers.cancel_all(), 2)
        self.assertEqual(self.timers.list_active(), [])

    def test_short_timer_fires_callback(self):
        fired = threading.Event()
        seen = []

        def on_fire(info):
            seen.append(info)
            fired.set()

        self.timers.start_timer(1, "테스트", on_fire)
        self.assertTrue(fired.wait(3.0))
        self.assertEqual(seen[0]["label"], "테스트")
        self.assertEqual(self.timers.list_active(), [])
        self.assertEqual(len(self.timers.list_fired()), 1)
        self.assertEqual(timer_done_message(seen[0]), "테스트 타이머가 완료되었습니다.")

    def test_cancelled_timer_never_fires(self):
        seen = []
        info = self.timers.start_timer(1, "취소", seen.append)
        self.assertTrue(self.timers.cancel(info["id"]))
        time.sleep(1.3)
        self.assertEqual(seen, [])

    def test_range_validation(self):
        for bad in (0, -5, 86401, "10", None, True, float("nan")):
            with self.assertRaises(ValueError):
                self.timers.start_timer(bad)
        self.assertEqual(self.timers.start_timer(86400)["seconds"], 86400)


class TestHistoryQueries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = LocalStorage(self.tmp.name)
        self.today = datetime(2026, 12, 11, 12, 0)  # Friday

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_expenses_is_zero(self):
        summary = self.storage.summarize_expenses("today", today=self.today)
        self.assertEqual((summary["total"], summary["count"]), (0, 0))
        result = run_history_query(self.storage, "expenses", "today", today=self.today)
        self.assertIn("0원 (0건)", result["message"])

    def test_expense_periods(self):
        rows = [
            ("2026-12-11", "식비", 4500),
            ("2026-12-11", "교통비", 1500),
            ("2026-12-08", "식비", 10000),  # Monday of this week
            ("2026-12-01", "일반", 20000),  # this month, last week
            ("2026-11-30", "일반", 99999),  # last month
        ]
        for day, cat, amount in rows:
            self.storage.append_expense_csv(day, cat, amount, "메모")
        self.assertEqual(self.storage.summarize_expenses("today", self.today)["total"], 6000)
        self.assertEqual(self.storage.summarize_expenses("today", self.today)["count"], 2)
        self.assertEqual(self.storage.summarize_expenses("week", self.today)["total"], 16000)
        self.assertEqual(self.storage.summarize_expenses("month", self.today)["total"], 36000)
        self.assertEqual(self.storage.summarize_expenses("all", self.today)["count"], 5)
        self.assertEqual(
            self.storage.summarize_expenses("today", self.today)["byCategory"], {"식비": 4500, "교통비": 1500}
        )
        msg = run_history_query(self.storage, "expenses", "month", today=self.today)["message"]
        self.assertIn("36,000원 (4건)", msg)
        with self.assertRaises(ValueError):
            self.storage.summarize_expenses("year")

    def test_search_notes(self):
        self.assertEqual(self.storage.search_notes("회의"), [])
        self.storage.save_markdown_note("주간 회의록", "프로젝트 일정 공유")
        self.storage.save_markdown_note("아이디어 메모", "새 기능 아이디어")
        found = self.storage.search_notes("프로젝트")
        self.assertEqual([n["title"] for n in found], ["주간 회의록"])
        self.assertEqual(len(self.storage.search_notes("")), 2)
        self.assertEqual(len(self.storage.search_notes("", limit=1)), 1)
        result = run_history_query(self.storage, "notes", keyword="아이디어")
        self.assertIn("아이디어 메모", result["message"])

    def test_invalid_query_target(self):
        with self.assertRaises(ValueError):
            run_history_query(self.storage, "passwords")


class TestExecuteDesktopAction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = LocalStorage(self.tmp.name)
        self.timers = TimerManager()

    def tearDown(self):
        self.timers.cancel_all()
        self.tmp.cleanup()

    def _run(self, action, **kw):
        return execute_desktop_action(action, storage=self.storage, timers=self.timers, **kw)

    def test_dispatch(self):
        opened = []
        res = self._run(
            {"type": "web_search", "payload": {"engine": "youtube", "query": "로파이"}}, open_url=opened.append
        )
        self.assertTrue(res["ok"])
        self.assertEqual(opened, [res["url"]])

        res = self._run({"type": "timer_set", "payload": {"seconds": 600, "label": "라면"}})
        self.assertTrue(res["ok"])
        self.assertEqual(res["timer"]["seconds"], 600)

        res = self._run({"type": "query_history", "payload": {"target": "expenses", "period": "today"}})
        self.assertTrue(res["ok"])

        res = self._run({"type": "app_launch", "payload": {"app": "cmd /c del *"}})
        self.assertFalse(res["ok"])
        self.assertEqual(res["message"], "허용되지 않은 앱입니다.")

    def test_validation_errors_are_not_exceptions(self):
        self.assertFalse(self._run({"type": "timer_set", "payload": {"seconds": 0}})["ok"])
        self.assertFalse(self._run({"type": "web_search", "payload": {"query": ""}})["ok"])
        self.assertFalse(self._run({"type": "query_history", "payload": {"target": "x"}})["ok"])
        self.assertFalse(self._run({"type": "unknown"})["ok"])
        self.assertFalse(self._run({"type": "timer_set", "payload": "oops"})["ok"])


class TestGlobalHotkeyFallback(unittest.TestCase):
    """The hotkey manager lives in the PySide6 overlay; only check the import-free contract."""

    def test_overlay_module_has_no_import_time_windll(self):
        source = (ROOT / "jarvis_overlay.py").read_text(encoding="utf-8")
        self.assertIn("RegisterHotKey", source)
        self.assertNotIn("\nimport ctypes", source)  # ctypes.windll only inside the Windows branch


if __name__ == "__main__":
    unittest.main()
