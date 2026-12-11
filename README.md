# Voice AI Assistant (로컬 음성 인식 & 내용 판단 AI 비서)

내 PC에서 바로 실행되는 **로컬 앱 / Windows `.exe`** 형태의 AI 음성 비서입니다. 별도 유료 API 없이 즉시 실행되며, 발화 판단 기록은 로컬 SQLite(`data/assistant.db`)에 저장되고 메모·지출·일정은 실행 파일 옆 `data/` 폴더(`data/notes/`, `data/logs/expenses.csv`, `data/calendar/`)에 영구 저장됩니다.

## Windows `.exe`로 바로 실행하기

### 방법 1: GitHub Actions에서 자동 빌드된 `.exe` 다운로드 (Python 설치 불필요)
1. 이 저장소를 GitHub에 푸시하면 `.github/workflows/build-windows-exe.yml`가 `windows-latest` 환경에서 자동으로 `VoiceAIAssistant.exe`를 빌드합니다.
2. GitHub 저장소의 **Actions → Build Windows EXE → Artifacts**에서 `VoiceAIAssistant-Windows-EXE`를 다운로드해 압축을 풀고 `VoiceAIAssistant.exe`를 더블클릭하면 바로 실행됩니다.
3. `v1.0.0` 같은 태그를 푸시하면 **Releases** 탭에도 `VoiceAIAssistant.exe`가 자동 첨부됩니다.

### 방법 2: Windows PC에서 직접 `.exe` 빌드
Windows PC에서 `build_windows_exe.bat`을 더블클릭하거나 터미널에서 아래 명령을 실행하면 `dist\VoiceAIAssistant.exe`가 생성됩니다.
```bat
build_windows_exe.bat
```

> 참고: `VoiceAIAssistant.exe`는 기본적으로 네이티브 데스크톱 창(`pywebview`)으로 열리며, 브라우저로 열고 싶으면 `VoiceAIAssistant.exe --browser`로 실행할 수 있습니다.

## 소스 코드로 바로 실행하기 (macOS / Linux / Windows)
```bash
# 추가 설치 없이 Python 3 표준 라이브러리만으로 실행
python3 local_app.py

# 네이티브 데스크톱 창으로 실행 (선택)
pip install -r requirements-optional.txt
python3 local_app.py --window

# 간편 실행 스크립트
# Windows: run_local.bat
# macOS / Linux: ./run_local.sh
```

## 데스크톱 오버레이 모드 (PySide6)
`jarvis_overlay.py`를 실행하면 Windows 바탕화면 위에 투명 플로팅 오브와 글래스 HUD 드로어 형태로 음성 비서를 띄울 수 있습니다.
```bash
python jarvis_overlay.py
```

## 프로젝트 구조
- `local_app.py` — 로컬 웹/네이티브 앱 엔트리포인트
- `jarvis_overlay.py` — PySide6 기반 플로팅 데스크톱 오버레이 UI
- `backend/` — 음성 인식 및 로컬 판단 백엔드 모듈
- `src/`, `styles/`, `index.html` — 프론트엔드 UI
- `tests/` — Node.js 및 Python 단위 테스트
- `build_windows_exe.bat`, `voice_assistant.spec` — Windows `.exe` 빌드 설정

## 판단 엔진 옵션 (모두 무료)
1. **로컬 한국어 판단 엔진 (기본 내장)**: 인터넷·API 키 없이 즉시 동작
2. **Ollama 로컬 LLM (완전 오프라인)**: PC에 Ollama 설치 후 설정에서 `Ollama` 선택 (예: `gemma3`, `qwen2.5`)
3. **Google Gemini 2.5 Flash (무료 티어)**: 설정에서 Gemini API 키 입력

## 테스트 실행
```bash
npm test
```
