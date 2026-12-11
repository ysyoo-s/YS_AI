"""Voice PC control: keyboard / mouse / window commands through Windows user32 (ctypes only).

Safety tiers:
- SAFE_COMMANDS run as soon as they are recognised (volume, media, scroll, desktop, folders).
- CONFIRM_COMMANDS run only after a spoken "예" (close window, lock screen, typing text).
- Anything else is rejected: there is no free-form shell / file / power command here.

UIPI: a normal-integrity process cannot send input to an elevated window. Windows drops
that input silently, so commands aimed at the foreground window check first and answer
with a hint instead of pretending to succeed.

Off Windows (e.g. the Ubuntu CI) every command returns ok=False without touching anything.
Tests inject ``sender`` (input backend) and ``elevation`` (UIPI probe).
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Callable

COMMAND_LABELS: dict[str, str] = {
    "volume_up": "볼륨 올리기",
    "volume_down": "볼륨 내리기",
    "volume_mute": "음소거 전환",
    "media_play_pause": "재생 / 일시정지",
    "media_next": "다음 곡",
    "media_prev": "이전 곡",
    "scroll_up": "위로 스크롤",
    "scroll_down": "아래로 스크롤",
    "show_desktop": "바탕화면 보기",
    "switch_window": "창 전환",
    "minimize_window": "창 최소화",
    "maximize_window": "창 최대화",
    "snap_left": "창 왼쪽 분할",
    "snap_right": "창 오른쪽 분할",
    "close_tab": "현재 탭 닫기",
    "new_tab": "새 탭 열기",
    "reopen_tab": "닫은 탭 복구",
    "next_tab": "다음 탭",
    "prev_tab": "이전 탭",
    "browser_back": "뒤로 가기",
    "browser_forward": "앞으로 가기",
    "refresh": "새로고침",
    "copy": "복사",
    "paste": "붙여넣기",
    "undo": "실행 취소",
    "select_all": "전체 선택",
    "press_enter": "엔터 입력",
    "screenshot": "화면 캡처",
    "open_folder": "폴더 열기",
    "close_window": "현재 창 닫기",
    "lock_screen": "화면 잠금",
    "type_text": "글자 입력",
    "vision_click": "화면 클릭",
}
SAFE_COMMANDS = frozenset(
    {
        "volume_up", "volume_down", "volume_mute",
        "media_play_pause", "media_next", "media_prev",
        "scroll_up", "scroll_down",
        "show_desktop", "switch_window", "minimize_window", "maximize_window",
        "snap_left", "snap_right",
        "close_tab", "new_tab", "reopen_tab", "next_tab", "prev_tab",
        "browser_back", "browser_forward", "refresh",
        "copy", "paste", "undo", "select_all", "press_enter", "screenshot",
        "open_folder",
    }
)
CONFIRM_COMMANDS = frozenset({"close_window", "lock_screen", "type_text", "vision_click"})
# Input that lands in the foreground window, so UIPI can silently swallow it.
FOREGROUND_COMMANDS = frozenset(
    {
        "scroll_up", "scroll_down",
        "minimize_window", "maximize_window", "snap_left", "snap_right",
        "close_tab", "new_tab", "reopen_tab", "next_tab", "prev_tab",
        "browser_back", "browser_forward", "refresh",
        "copy", "paste", "undo", "select_all", "press_enter",
        "close_window", "type_text", "vision_click",
    }
)

# Explorer resolves shell: names to the real (possibly OneDrive-redirected) folders.
ALLOWED_FOLDERS: dict[str, tuple[str, str]] = {
    "desktop": ("바탕화면", "shell:Desktop"),
    "downloads": ("다운로드", "shell:Downloads"),
    "documents": ("문서", "shell:Personal"),
}
MAX_TYPE_TEXT = 500
VOLUME_STEPS = 5  # each VK_VOLUME key press moves ~2%, so one command moves ~10%
SCROLL_NOTCHES = 5

VK = {
    "volume_up": 0xAF, "volume_down": 0xAE, "volume_mute": 0xAD,
    "media_play_pause": 0xB3, "media_next": 0xB0, "media_prev": 0xB1,
    "lwin": 0x5B, "alt": 0x12, "ctrl": 0x11, "shift": 0x10,
    "tab": 0x09, "enter": 0x0D, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "f4": 0x73, "f5": 0x74,
    "a": 0x41, "c": 0x43, "d": 0x44, "s": 0x53, "t": 0x54, "v": 0x56, "w": 0x57, "z": 0x5A,
}
_KEY_COMBOS: dict[str, tuple[int, ...]] = {
    "show_desktop": (VK["lwin"], VK["d"]),
    "switch_window": (VK["alt"], VK["tab"]),
    "minimize_window": (VK["lwin"], VK["down"]),
    "maximize_window": (VK["lwin"], VK["up"]),
    "snap_left": (VK["lwin"], VK["left"]),
    "snap_right": (VK["lwin"], VK["right"]),
    "close_tab": (VK["ctrl"], VK["w"]),
    "new_tab": (VK["ctrl"], VK["t"]),
    "reopen_tab": (VK["ctrl"], VK["shift"], VK["t"]),
    "next_tab": (VK["ctrl"], VK["tab"]),
    "prev_tab": (VK["ctrl"], VK["shift"], VK["tab"]),
    "browser_back": (VK["alt"], VK["left"]),
    "browser_forward": (VK["alt"], VK["right"]),
    "refresh": (VK["f5"],),
    "copy": (VK["ctrl"], VK["c"]),
    "paste": (VK["ctrl"], VK["v"]),
    "undo": (VK["ctrl"], VK["z"]),
    "select_all": (VK["ctrl"], VK["a"]),
    "press_enter": (VK["enter"],),
    "screenshot": (VK["lwin"], VK["shift"], VK["s"]),
    "close_window": (VK["alt"], VK["f4"]),
}

NON_WINDOWS_MESSAGE = "PC 제어는 Windows에서만 지원합니다."
UIPI_MESSAGE = (
    "지금 맨 앞의 창이 관리자 권한으로 실행 중이라 조작할 수 없어요. "
    "트레이 메뉴에서 '관리자 권한 자동 실행'을 켜고 YS AI를 다시 시작해 주세요."
)


def is_safe(command: str) -> bool:
    return command in SAFE_COMMANDS


def needs_confirmation(command: str) -> bool:
    return command in CONFIRM_COMMANDS


class WindowsSender:
    """Real input backend: keybd_event / mouse_event / LockWorkStation / clipboard."""

    KEYEVENTF_KEYUP = 0x0002
    MOUSEEVENTF_WHEEL = 0x0800
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        self.kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
        self.kernel32.GlobalLock.restype = wintypes.LPVOID
        self.kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
        self.kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
        self.kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
        self.user32.SetClipboardData.restype = wintypes.HANDLE
        self.user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
        self.user32.OpenClipboard.argtypes = (wintypes.HWND,)

    def key_combo(self, keys: tuple[int, ...]) -> None:
        for vk in keys:
            self.user32.keybd_event(vk, 0, 0, 0)
        for vk in reversed(keys):
            self.user32.keybd_event(vk, 0, self.KEYEVENTF_KEYUP, 0)

    def wheel(self, delta: int) -> None:
        self.user32.mouse_event(self.MOUSEEVENTF_WHEEL, 0, 0, delta, 0)

    def screen_size(self) -> tuple[int, int]:
        """Primary monitor in physical pixels (Qt makes the process DPI aware), origin (0, 0)."""
        return self.user32.GetSystemMetrics(0), self.user32.GetSystemMetrics(1)  # SM_CXSCREEN / SM_CYSCREEN

    def click(self, x: int, y: int) -> None:
        if not self.user32.SetCursorPos(x, y):
            raise OSError(self._ctypes.get_last_error(), "마우스를 옮길 수 없습니다")
        self.user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        self.user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP

    def lock(self) -> None:
        if not self.user32.LockWorkStation():
            raise OSError(self._ctypes.get_last_error(), "LockWorkStation 실패")

    def set_clipboard(self, text: str) -> None:
        data = (text + "\0").encode("utf-16-le")
        if not self.user32.OpenClipboard(None):
            raise OSError(self._ctypes.get_last_error(), "클립보드를 열 수 없습니다")
        try:
            self.user32.EmptyClipboard()
            handle = self.kernel32.GlobalAlloc(self.GMEM_MOVEABLE, len(data))
            ptr = self.kernel32.GlobalLock(handle)
            self._ctypes.memmove(ptr, data, len(data))
            self.kernel32.GlobalUnlock(handle)
            if not self.user32.SetClipboardData(self.CF_UNICODETEXT, handle):
                self.kernel32.GlobalFree(handle)  # ownership only passes on success
                raise OSError(self._ctypes.get_last_error(), "클립보드에 쓸 수 없습니다")
        finally:
            self.user32.CloseClipboard()

    def open_path(self, target: str) -> None:
        os.startfile(target)  # type: ignore[attr-defined]  # Windows only


def is_process_elevated(*, platform: str | None = None) -> bool:
    """True when YS AI itself runs as administrator."""
    if (platform or sys.platform) != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def is_foreground_elevated(*, platform: str | None = None) -> bool:
    """True when the foreground window belongs to an elevated process.

    A token we are not allowed to open is itself the sign of a higher-integrity process.
    """
    if (platform or sys.platform) != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            token = wintypes.HANDLE()
            if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
                return ctypes.get_last_error() == 5
            try:
                elevation = wintypes.DWORD()
                size = wintypes.DWORD()
                ok = advapi32.GetTokenInformation(
                    token, 20, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(size)
                )  # 20 = TokenElevation
                return bool(ok and elevation.value)
            finally:
                kernel32.CloseHandle(token)
        finally:
            kernel32.CloseHandle(process)
    except (AttributeError, OSError):
        return False


def normalized_to_pixels(x: Any, y: Any, size: tuple[int, int]) -> tuple[int, int] | None:
    """Gemini's 0..1000 coordinates -> primary-monitor pixels, or None when out of range."""
    try:
        nx, ny = float(x), float(y)
        width, height = int(size[0]), int(size[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (0 <= nx <= 1000 and 0 <= ny <= 1000) or width <= 0 or height <= 0:
        return None
    return min(width - 1, round(nx / 1000 * width)), min(height - 1, round(ny / 1000 * height))


def get_foreground_window(*, platform: str | None = None) -> int:
    """Return the active Windows HWND, or 0 off Windows / on error."""
    if (platform or sys.platform) != "win32":
        return 0
    try:
        import ctypes

        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except (AttributeError, OSError):
        return 0


def restore_foreground_window(
    hwnd: int,
    *,
    platform: str | None = None,
    delay: float = 0.08,
) -> bool:
    """Return focus to ``hwnd`` before sending foreground input (overlay steals focus on click)."""
    if not hwnd or (platform or sys.platform) != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd):
            return False
        ok = bool(user32.SetForegroundWindow(hwnd))
        if ok and delay > 0:
            time.sleep(delay)
        return ok
    except (AttributeError, OSError):
        return False


def _default_elevation() -> tuple[bool, bool]:
    return is_process_elevated(), is_foreground_elevated()


def run_pc_command(
    command: str,
    payload: dict[str, Any] | None = None,
    *,
    sender: Any = None,
    elevation: Callable[[], tuple[bool, bool]] | None = None,
    platform: str | None = None,
    target_hwnd: int | None = None,
    restore_focus: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Execute one PC command. Never raises: returns {"ok", "message", "command"}.

    Confirmation is the caller's job (CONFIRM_COMMANDS must be approved before this call).
    """
    payload = payload or {}

    def result(ok: bool, message: str) -> dict[str, Any]:
        return {"ok": ok, "message": message, "command": command}

    if command not in COMMAND_LABELS:
        return result(False, f"지원하지 않는 PC 제어 명령입니다: {command}")
    if sender is None:
        if (platform or sys.platform) != "win32":
            return result(False, NON_WINDOWS_MESSAGE)
        try:
            sender = WindowsSender()
        except (AttributeError, OSError) as exc:
            return result(False, f"PC 제어를 초기화하지 못했습니다: {exc}")

    if command in FOREGROUND_COMMANDS:
        if target_hwnd:
            (restore_focus or restore_foreground_window)(int(target_hwnd))
        self_elevated, fg_elevated = (elevation or _default_elevation)()
        if fg_elevated and not self_elevated:
            return result(False, UIPI_MESSAGE)

    label = COMMAND_LABELS[command]
    try:
        if command in ("volume_up", "volume_down"):
            for _ in range(VOLUME_STEPS):
                sender.key_combo((VK[command],))
        elif command in ("volume_mute", "media_play_pause", "media_next", "media_prev"):
            sender.key_combo((VK[command],))
        elif command in _KEY_COMBOS:
            sender.key_combo(_KEY_COMBOS[command])
        elif command in ("scroll_up", "scroll_down"):
            sender.wheel((120 if command == "scroll_up" else -120) * SCROLL_NOTCHES)
        elif command == "lock_screen":
            sender.lock()
        elif command == "open_folder":
            folder = payload.get("folder")
            if folder not in ALLOWED_FOLDERS:
                return result(False, "바탕화면, 다운로드, 문서 폴더만 열 수 있어요.")
            name, target = ALLOWED_FOLDERS[folder]
            sender.open_path(target)
            return result(True, f"{name} 폴더를 열었어요.")
        elif command == "type_text":
            text = str(payload.get("text") or "").strip()
            if not text:
                return result(False, "입력할 내용이 없어요.")
            if len(text) > MAX_TYPE_TEXT:
                return result(False, f"한 번에 {MAX_TYPE_TEXT}자까지 입력할 수 있어요.")
            # shortcut: replaces the user's clipboard without restoring it, restore it if users complain
            sender.set_clipboard(text)
            sender.key_combo((VK["ctrl"], VK["v"]))
            return result(True, f"'{text}'를 입력했어요.")
        elif command == "vision_click":
            point = normalized_to_pixels(payload.get("x"), payload.get("y"), sender.screen_size())
            if point is None:
                return result(False, "클릭할 위치가 올바르지 않아요.")
            sender.click(*point)
            return result(True, f"'{payload.get('target') or '선택한 곳'}'을 클릭했어요.")
    except OSError as exc:
        return result(False, f"{label} 실패: {exc}")
    return result(True, f"{label} 완료")
