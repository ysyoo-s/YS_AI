"""Windows "run at sign-in" management via HKCU\\...\\CurrentVersion\\Run.

- Per-user key: no administrator rights needed.
- ``winreg`` is imported lazily inside the Windows branch, so importing this module on
  Linux/macOS (e.g. the Ubuntu CI) never fails. Every function accepts ``platform`` and
  ``reg`` (a winreg-compatible object) so tests can inject a fake registry.
- Functions never raise: failures come back as ``(False, message)`` / ``False``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "VoiceAIAssistant"
NON_WINDOWS_MESSAGE = "Windows에서만 시작 프로그램 등록을 지원합니다."


def _is_windows(platform: str | None) -> bool:
    return (platform or sys.platform) == "win32"


def _load_reg(reg: Any) -> Any:
    if reg is not None:
        return reg
    import winreg  # noqa: PLC0415 - Windows only, imported lazily on purpose

    return winreg


def default_script_path() -> Path:
    """The overlay entry point used when running from source."""
    return Path(__file__).resolve().parent.parent / "jarvis_overlay.py"


def build_startup_command(
    frozen: bool | None = None,
    executable: str | None = None,
    script_path: Path | str | None = None,
) -> str:
    """Command line stored in the Run key; every path is quoted (spaces are common)."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    exe = executable or sys.executable
    if is_frozen:
        return f'"{exe}"'
    if executable is None and exe.lower().endswith("python.exe"):
        # Prefer the windowless interpreter so no console flashes at sign-in.
        pythonw = Path(exe).with_name("pythonw.exe")
        if pythonw.exists():
            exe = str(pythonw)
    script = Path(script_path) if script_path is not None else default_script_path()
    return f'"{exe}" "{script}"'


def get_startup_command(*, platform: str | None = None, reg: Any = None) -> str | None:
    """The registered command, or None when not registered / not Windows / unreadable."""
    if not _is_windows(platform):
        return None
    try:
        winreg = _load_reg(reg)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, STARTUP_VALUE_NAME)
        return str(value) if value else None
    except (FileNotFoundError, OSError, ImportError):
        return None


def is_startup_enabled(*, platform: str | None = None, reg: Any = None) -> bool:
    return get_startup_command(platform=platform, reg=reg) is not None


def set_startup_enabled(
    enabled: bool,
    command: str | None = None,
    *,
    platform: str | None = None,
    reg: Any = None,
) -> tuple[bool, str]:
    """Register (enabled=True) or remove the Run entry. Returns (ok, message)."""
    if not _is_windows(platform):
        return False, NON_WINDOWS_MESSAGE
    try:
        winreg = _load_reg(reg)
    except ImportError:
        return False, NON_WINDOWS_MESSAGE

    if enabled:
        cmd = command or build_startup_command()
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, STARTUP_VALUE_NAME, 0, winreg.REG_SZ, cmd)
        except OSError as exc:
            return False, f"시작 프로그램 등록 실패: {exc}"
        return True, "Windows 시작 시 자동 실행을 켰습니다."

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, STARTUP_VALUE_NAME)
    except FileNotFoundError:
        pass  # already removed: treat as success
    except OSError as exc:
        return False, f"시작 프로그램 해제 실패: {exc}"
    return True, "Windows 시작 시 자동 실행을 껐습니다."
