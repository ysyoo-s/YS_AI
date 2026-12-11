"""Safe desktop command executors: allowlisted app launcher, search URLs, timers, history queries.

Security model:
- Apps are launched only from the fixed ALLOWED_APPS table. The spoken/requested value is
  used purely as a lookup key; it is never passed to a shell or used as an argument, so
  inputs such as "cmd /c del ..." are rejected before anything runs (shell=False always).
- Standard library only (no extra packages), so CI and the .exe build are unaffected.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any, Callable

MIN_TIMER_SECONDS = 1
MAX_TIMER_SECONDS = 24 * 60 * 60

# key -> (label, candidate executables). Candidates may contain %ENV% variables; the first
# one that exists (or resolves on PATH) is used. Only these exact programs can be started.
ALLOWED_APPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "notepad": ("메모장", ("notepad.exe",)),
    "calc": ("계산기", ("calc.exe",)),
    "explorer": ("파일 탐색기", ("explorer.exe",)),
    "chrome": (
        "크롬",
        (
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
            "chrome.exe",
        ),
    ),
    "edge": (
        "엣지",
        (
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe",
        ),
    ),
    "code": (
        "VS Code",
        (
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%ProgramFiles%\Microsoft VS Code\Code.exe",
            "code.cmd",
        ),
    ),
    "terminal": ("터미널", ("wt.exe", "powershell.exe")),
    "taskmgr": ("작업 관리자", ("taskmgr.exe",)),
    "paint": ("그림판", ("mspaint.exe",)),
    "excel": (
        "엑셀",
        (
            r"%ProgramFiles%\Microsoft Office\root\Office16\EXCEL.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\EXCEL.EXE",
            "excel.exe",
        ),
    ),
    "word": (
        "워드",
        (
            r"%ProgramFiles%\Microsoft Office\root\Office16\WINWORD.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\WINWORD.EXE",
            "winword.exe",
        ),
    ),
    "powerpoint": (
        "파워포인트",
        (
            r"%ProgramFiles%\Microsoft Office\root\Office16\POWERPNT.EXE",
            r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\POWERPNT.EXE",
            "powerpnt.exe",
        ),
    ),
    "kakaotalk": (
        "카카오톡",
        (
            r"%ProgramFiles(x86)%\Kakao\KakaoTalk\KakaoTalk.exe",
            r"%ProgramFiles%\Kakao\KakaoTalk\KakaoTalk.exe",
            "KakaoTalk.exe",
        ),
    ),
    "discord": (
        "디스코드",
        (
            r"%LOCALAPPDATA%\Discord\Update.exe",
            "Discord.exe",
        ),
    ),
    "spotify": (
        "스포티파이",
        (
            r"%APPDATA%\Spotify\Spotify.exe",
            "Spotify.exe",
        ),
    ),
}

SEARCH_URL_TEMPLATES = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "naver": "https://search.naver.com/search.naver?query={q}",
}

# key -> (label, url). Only these exact sites can be opened by "유튜브 켜줘" style commands.
ALLOWED_SITES: dict[str, tuple[str, str]] = {
    "youtube": ("유튜브", "https://www.youtube.com"),
    "naver": ("네이버", "https://www.naver.com"),
    "google": ("구글", "https://www.google.com"),
    "gmail": ("지메일", "https://mail.google.com"),
    "calendar": ("구글 캘린더", "https://calendar.google.com"),
    "github": ("깃허브", "https://github.com"),
    "notion": ("노션", "https://www.notion.so"),
    "chatgpt": ("챗GPT", "https://chatgpt.com"),
}

PERIOD_LABELS = {"today": "오늘", "week": "이번 주", "month": "이번 달", "all": "전체"}


# ---------------------------------------------------------------------------
# App launcher
# ---------------------------------------------------------------------------


def normalize_app_key(app_key: Any) -> str | None:
    """Return the allowlist key for ``app_key`` or None. No fuzzy matching on purpose."""
    if not isinstance(app_key, str):
        return None
    key = app_key.strip().lower()
    return key if key in ALLOWED_APPS else None


def resolve_app_executable(app_key: str, which: Callable[[str], str | None] = shutil.which) -> str | None:
    key = normalize_app_key(app_key)
    if key is None:
        return None
    for candidate in ALLOWED_APPS[key][1]:
        expanded = os.path.expandvars(candidate)
        if os.path.isabs(expanded):
            if os.path.isfile(expanded):
                return expanded
            continue
        found = which(expanded)
        if found:
            return found
    return None


def launch_allowed_app(
    app_key: Any,
    *,
    popen: Callable[..., Any] = subprocess.Popen,
    platform: str | None = None,
    resolver: Callable[[str], str | None] | None = None,
) -> tuple[bool, str]:
    """Start an allowlisted Windows app. Returns (ok, message); never raises."""
    key = normalize_app_key(app_key)
    if key is None:
        return False, "허용되지 않은 앱입니다."
    label = ALLOWED_APPS[key][0]
    if (platform or sys.platform) != "win32":
        return False, f"{label} 실행은 Windows에서만 지원합니다."
    exe = (resolver or resolve_app_executable)(key)
    if not exe:
        return False, f"{label}을(를) 이 PC에서 찾지 못했습니다."
    try:
        popen([exe], shell=False, close_fds=True)
    except Exception as exc:  # noqa: BLE001 - report, don't crash the assistant
        return False, f"{label} 실행 실패: {exc}"
    return True, f"{label}을(를) 실행했습니다."


# ---------------------------------------------------------------------------
# Web search
# ---------------------------------------------------------------------------


def build_search_url(query: str, engine: str = "google") -> str:
    """Build a search URL with the query safely encoded (quote_plus)."""
    template = SEARCH_URL_TEMPLATES.get((engine or "google").strip().lower())
    if template is None:
        raise ValueError("지원하지 않는 검색 엔진입니다. (google, youtube, naver)")
    cleaned = (query or "").strip()
    if not cleaned:
        raise ValueError("검색어가 비어 있습니다.")
    return template.format(q=urllib.parse.quote_plus(cleaned))


# ---------------------------------------------------------------------------
# Allowlisted websites
# ---------------------------------------------------------------------------


def normalize_site_key(site: Any) -> str | None:
    """Return the ALLOWED_SITES key for a key or an exact allowlisted URL, else None.

    No prefix/substring matching: "https://www.youtube.com.evil.com" or
    "https://evil.com/?u=https://www.youtube.com" are rejected.
    """
    if not isinstance(site, str):
        return None
    value = site.strip()
    if value.lower() in ALLOWED_SITES:
        return value.lower()
    candidate = value.rstrip("/").lower()
    for key, (_label, url) in ALLOWED_SITES.items():
        if candidate == url.lower():
            return key
    return None


def open_allowed_site(site: Any, open_url: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """Open an allowlisted site. Returns {"ok", "message", "url"?}; never raises.

    ``open_url`` None means the caller (the web UI) opens the tab itself.
    """
    key = normalize_site_key(site)
    if key is None:
        return {"ok": False, "message": "허용되지 않은 사이트입니다."}
    label, url = ALLOWED_SITES[key]
    if open_url is not None:
        try:
            open_url(url)
        except Exception as exc:  # noqa: BLE001 - report, don't crash the assistant
            return {"ok": False, "message": f"{label}을(를) 열지 못했습니다: {exc}"}
    return {"ok": True, "message": f"{label}을(를) 열었습니다.", "url": url, "site": key}


# ---------------------------------------------------------------------------
# Timers
# ---------------------------------------------------------------------------


def validate_timer_seconds(seconds: Any) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError("타이머 시간은 숫자(초)여야 합니다.")
    if seconds != seconds:  # NaN
        raise ValueError("타이머 시간은 숫자(초)여야 합니다.")
    if not MIN_TIMER_SECONDS <= float(seconds) <= MAX_TIMER_SECONDS:
        raise ValueError("타이머는 1초부터 24시간까지 설정할 수 있습니다.")
    value = int(round(float(seconds)))
    if not MIN_TIMER_SECONDS <= value <= MAX_TIMER_SECONDS:
        raise ValueError("타이머는 1초부터 24시간까지 설정할 수 있습니다.")
    return value


class TimerManager:
    """Thread-safe countdown timers (threading.Timer) with completion callbacks."""

    def __init__(self, clock: Callable[[], float] = time.time, keep_fired: int = 20):
        self._clock = clock
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._active: dict[int, dict[str, Any]] = {}
        self._threads: dict[int, threading.Timer] = {}
        self._fired: list[dict[str, Any]] = []
        self._keep_fired = keep_fired

    def start_timer(
        self,
        seconds: Any,
        label: str = "타이머",
        on_fire: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        value = validate_timer_seconds(seconds)
        now = self._clock()
        with self._lock:
            timer_id = next(self._ids)
            info = {
                "id": timer_id,
                "label": (label or "타이머").strip()[:40] or "타이머",
                "seconds": value,
                "startedAt": now,
                "endsAt": now + value,
            }
            thread = threading.Timer(value, self._fire, args=(timer_id, on_fire))
            thread.daemon = True
            self._active[timer_id] = info
            self._threads[timer_id] = thread
        thread.start()
        return self._public(info, now)

    def _fire(self, timer_id: int, on_fire: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            info = self._active.pop(timer_id, None)
            self._threads.pop(timer_id, None)
            if info is None:  # cancelled meanwhile
                return
            fired = {**info, "firedAt": self._clock()}
            self._fired.append(fired)
            del self._fired[: -self._keep_fired]
        if on_fire is not None:
            try:
                on_fire(dict(fired))
            except Exception:  # noqa: BLE001 - a UI callback must not kill the timer thread
                pass

    @staticmethod
    def _public(info: dict[str, Any], now: float) -> dict[str, Any]:
        return {**info, "remainingSeconds": max(0, int(round(info["endsAt"] - now)))}

    def list_active(self) -> list[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            items = [self._public(info, now) for info in self._active.values()]
        return sorted(items, key=lambda item: item["endsAt"])

    def list_fired(self, since: float = 0.0) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._fired if item["firedAt"] > since]

    def cancel(self, timer_id: int) -> bool:
        with self._lock:
            thread = self._threads.pop(timer_id, None)
            info = self._active.pop(timer_id, None)
        if thread is not None:
            thread.cancel()
        return info is not None

    def cancel_all(self) -> int:
        with self._lock:
            threads = list(self._threads.values())
            count = len(self._active)
            self._threads.clear()
            self._active.clear()
        for thread in threads:
            thread.cancel()
        return count


def timer_done_message(info: dict[str, Any]) -> str:
    label = info.get("label") or "타이머"
    return "타이머가 완료되었습니다." if label == "타이머" else f"{label} 타이머가 완료되었습니다."


# ---------------------------------------------------------------------------
# Local history queries
# ---------------------------------------------------------------------------


def run_history_query(
    storage: Any,
    target: str,
    period: str = "all",
    keyword: str = "",
    today: datetime | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Answer "오늘 지출 얼마야?" style questions from local data. Never raises on empty data."""
    if period not in PERIOD_LABELS:
        raise ValueError("조회 기간은 today, week, month, all 중 하나여야 합니다.")
    period_label = PERIOD_LABELS[period]

    if target == "expenses":
        summary = storage.summarize_expenses(period, today=today)
        message = f"{period_label} 지출은 {summary['total']:,}원 ({summary['count']}건)입니다."
        if summary["byCategory"]:
            top = ", ".join(f"{k} {v:,}원" for k, v in summary["byCategory"].items())
            message += f" 분류별: {top}"
        return {"ok": True, "target": target, "period": period, "message": message, "summary": summary}

    if target == "notes":
        notes = storage.search_notes(keyword, limit=limit)
        if not notes:
            message = f"'{keyword}' 관련 메모가 없습니다." if keyword else "저장된 메모가 없습니다."
        else:
            titles = ", ".join(n["title"] for n in notes)
            head = f"'{keyword}' 관련 메모 {len(notes)}건" if keyword else f"최근 메모 {len(notes)}건"
            message = f"{head}: {titles}"
        return {"ok": True, "target": target, "period": period, "message": message, "items": notes}

    if target == "history":
        ref = today or datetime.now()
        matched = storage.search_history(keyword=keyword, period=period, limit=limit, today=ref)
        rows = [
            {
                "timestamp": item.get("timestamp", ""),
                "transcript": item.get("transcript", ""),
                "intentLabel": item.get("intentLabel", item.get("intent", "")),
            }
            for item in matched
        ]
        if not rows:
            if keyword:
                message = f"{period_label} '{keyword}' 관련 대화 기록이 없습니다."
            else:
                message = f"{period_label} 판단 기록이 없습니다."
        else:
            listed = " / ".join(r["transcript"][:24] for r in rows)
            if keyword:
                message = f"{period_label} '{keyword}' 관련 기록 {len(rows)}건: {listed}"
            else:
                message = f"{period_label} 최근 기록 {len(rows)}건: {listed}"
        return {"ok": True, "target": target, "period": period, "message": message, "items": rows}

    raise ValueError("조회 대상은 expenses, notes, history 중 하나여야 합니다.")


# ---------------------------------------------------------------------------
# Shared dispatcher (local_app.py /api/execute and jarvis_overlay.py)
# ---------------------------------------------------------------------------

DESKTOP_ACTION_TYPES = ("app_launch", "web_open", "web_search", "timer_set", "query_history")


def execute_desktop_action(
    action: dict[str, Any],
    *,
    storage: Any,
    timers: TimerManager,
    on_timer_fire: Callable[[dict[str, Any]], None] | None = None,
    open_url: Callable[[str], Any] | None = None,
    launcher: Callable[[Any], tuple[bool, str]] = launch_allowed_app,
) -> dict[str, Any]:
    """Run one new-style action. Returns {"ok": bool, "message": str, ...}.

    Validation problems come back as ok=False (callers map that to HTTP 400).
    ``open_url`` is None for the web UI (the browser opens the tab itself).
    """
    action_type = action.get("type")
    payload = action.get("payload") or {}
    if not isinstance(payload, dict):
        return {"ok": False, "message": "payload 형식이 올바르지 않습니다."}

    if action_type == "app_launch":
        ok, message = launcher(payload.get("app"))
        return {"ok": ok, "message": message, "app": payload.get("app") if ok else None}

    if action_type == "web_open":
        return open_allowed_site(payload.get("site") or payload.get("url"), open_url)

    if action_type == "web_search":
        try:
            url = build_search_url(payload.get("query") or "", payload.get("engine") or "google")
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        if open_url is not None:
            open_url(url)
        return {"ok": True, "message": "검색 결과를 열었습니다.", "url": url}

    if action_type == "timer_set":
        try:
            info = timers.start_timer(payload.get("seconds"), payload.get("label") or "타이머", on_timer_fire)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        from backend.judgment_engine import format_duration_ko

        return {
            "ok": True,
            "message": f"{format_duration_ko(info['seconds'])} 타이머를 시작했습니다.",
            "timer": info,
        }

    if action_type == "query_history":
        try:
            result = run_history_query(
                storage,
                payload.get("target") or "",
                payload.get("period") or "all",
                (payload.get("keyword") or "").strip(),
            )
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        return result

    return {"ok": False, "message": "알 수 없는 작업입니다."}
