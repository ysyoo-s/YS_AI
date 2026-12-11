# Voice AI Assistant (로컬 음성 인식 & 내용 판단 AI 비서)

내 PC에서 바로 실행되는 **로컬 앱** 형태의 AI 음성 비서입니다. 별도 유료 API나 복잡한 설치 없이 **Python 3 표준 라이브러리만으로 즉시 실행**되며, 발화 판단 기록은 로컬 SQLite(`data/assistant.db`)에 저장되고 메모·지출·일정은 실제 로컬 파일(`data/notes/`, `data/logs/expenses.csv`, `data/calendar/`)로 저장됩니다.

## 로컬 앱 실행 방법

### 1. 바로 실행 (추가 설치 불필요)
```bash
# macOS / Linux
./run_local.sh
# 또는
python3 local_app.py

# Windows
run_local.bat
```
실행하면 로컬 백엔드(`http://127.0.0.1:4173`)가 시작되고 앱 화면이 자동으로 열립니다.

### 2. 네이티브 데스크톱 창으로 실행 (선택)
```bash
pip install -r requirements-optional.txt
python3 local_app.py --window
```

## 판단 엔진 옵션 (모두 무료)
1. **로컬 한국어 판단 엔진 (기본 내장)**: 인터넷·API 키 없이 즉시 동작
2. **Ollama 로컬 LLM (완전 오프라인)**: PC에 Ollama 설치 후 설정에서 `Ollama` 선택 (예: `gemma3`, `qwen2.5`)
3. **Google Gemini 2.5 Flash (무료 티어)**: 설정에서 Gemini API 키 입력

## 테스트 실행
```bash
npm test
```

## 프로젝트 구조
```text
voice-ai-assistant/
├── local_app.py             # 로컬 앱 실행기 및 REST API 서버 (SQLite + 파일 저장)
├── run_local.sh             # macOS/Linux 실행 스크립트
├── run_local.bat            # Windows 실행 스크립트
├── backend/
│   ├── judgment_engine.py   # Python 판단 엔진 (로컬 규칙 + Ollama + Gemini)
│   └── storage.py           # SQLite 기록 및 Markdown/CSV/.ics 로컬 파일 저장
├── index.html               # 앱 UI
├── styles/main.css          # 디자인 시스템
├── src/                     # 프론트엔드 음성(STT/TTS), 판단, 플러그인 모듈
└── tests/                   # JS + Python 자동화 테스트
```
