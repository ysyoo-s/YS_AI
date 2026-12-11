# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for VoiceAIAssistant.exe (Floating Transparent J.A.R.V.I.S. Desktop Overlay)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all

project_root = Path(SPECPATH)

sd_datas, sd_binaries, sd_hidden = collect_all("sounddevice")
# v1.1 neural TTS: edge-tts (+ aiohttp / certifi CA bundle for its TLS websocket)
tts_datas, tts_binaries, tts_hidden = collect_all("edge_tts")

datas = [
    *sd_datas,
    *tts_datas,
]

binaries = [
    *sd_binaries,
    *tts_binaries,
]

hiddenimports = [
    "backend",
    "backend.judgment_engine",
    "backend.storage",
    "backend.native_voice",
    "backend.wake_word",
    "backend.desktop_actions",
    "backend.startup",
    "backend.app_logging",
    "backend.hud_config",
    "backend.pc_control",
    "backend.personas",
    "psutil",
    "speech_recognition",
    "numpy",
    *sd_hidden,
    "edge_tts",
    "aiohttp",
    "certifi",
    *tts_hidden,
]

a = Analysis(
    [str(project_root / "jarvis_overlay.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="VoiceAIAssistant",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
