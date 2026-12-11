# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building VoiceAIAssistant.exe (single-file Windows desktop app)."""

from pathlib import Path

project_root = Path(SPECPATH)

datas = [
    (str(project_root / "index.html"), "."),
    (str(project_root / "styles"), "styles"),
    (str(project_root / "src"), "src"),
]

hiddenimports = [
    "backend",
    "backend.judgment_engine",
    "backend.storage",
]

a = Analysis(
    [str(project_root / "local_app.py")],
    pathex=[str(project_root)],
    binaries=[],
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
