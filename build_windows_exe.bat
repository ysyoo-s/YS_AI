@echo off
setlocal
cd /d "%~dp0"

echo [1/3] Checking Python and installing build dependencies (pyinstaller, pywebview)...
python -m pip install --upgrade pip
python -m pip install -r requirements-build.txt
if errorlevel 1 (
    echo Failed to install build dependencies. Make sure Python 3.10+ is installed.
    pause
    exit /b 1
)

echo [2/3] Running unit tests...
python -m unittest discover -s tests -v
if errorlevel 1 (
    echo Tests failed. Aborting .exe build.
    pause
    exit /b 1
)

echo [3/3] Building VoiceAIAssistant.exe with PyInstaller...
python -m PyInstaller --clean --noconfirm voice_assistant.spec
if errorlevel 1 (
    echo PyInstaller build failed.
    pause
    exit /b 1
)

echo.
echo Build complete! Executable created at:
echo   %cd%\dist\VoiceAIAssistant.exe
echo.
explorer dist
pause
