# Voice AI Assistant (로컬 음성 인식 & 내용 판단 AI 비서) — v2.3.0

내 PC에서 바로 실행되는 **Windows 데스크톱 오버레이(`.exe`) / 로컬 웹 앱** 형태의 한국어 AI 음성 비서입니다. 유료 API 없이 바로 동작합니다.

데이터는 모두 실행 파일(또는 저장소) 옆 `data/` 폴더에 저장됩니다.

| 데이터 | 저장 위치 |
|---|---|
| 판단 기록·설정 | `data/assistant.db` (SQLite) |
| 메모 | `data/notes/` |
| 지출 | `data/logs/expenses.csv` |
| 일정 | `data/calendar/` |
| 앱 로그 | `data/logs/app.log` |

## 주요 기능

### 음성 인식과 내용 판단
- **할 수 있는 일:** 말을 듣고 일정 등록, 메모·회의록, 메일 초안, 지출 기록을 판단해 실행 카드를 만듭니다. 여러 작업을 한 번에 말해도 됩니다(복합 작업).
- **판단 엔진:** 로컬 한국어 엔진(기본, 오프라인), Ollama 로컬 LLM, Google Gemini 3.5 Flash(무료 티어) 중에서 고릅니다.

### 호출어 (Wake Word)
- **켜는 방법:** 호출어 대기를 켜면 "자비스"라고 불러 바로 명령할 수 있습니다.
  - "자비스, 내일 3시 회의 잡아줘"처럼 이어서 말해도 됩니다.
  - "자비스"라고만 부르면 "네, 말씀하세요"라고 답한 뒤 다음 말을 기다립니다.
- **설정:** 호출어 목록과 민감도를 바꿀 수 있습니다. 비서가 말하는 동안에는 자기 목소리에 반응하지 않습니다.
- **오프라인 엔진(선택):** `pip install openwakeword onnxruntime`을 설치하면 오프라인 ONNX 엔진을 쓸 수 있습니다. 설치하지 않았으면 기존 음성 인식 방식으로 자동 전환됩니다.
- **설정 공유:** 웹 앱과 오버레이가 같은 호출어 설정(SQLite)을 씁니다. 한쪽에서 바꾸면 다른 쪽에도 반영됩니다.

### 연속 통화 모드
- 웹 화면의 버튼이나 오버레이의 트레이, 우클릭 메뉴, 설정 창에서 "연속 통화"를 켜면 답변이 끝날 때마다 다시 듣습니다. 호출어는 필요 없습니다.
- "대화 끝" 또는 "통화 종료"라고 말하거나 버튼을 다시 누르면 끝납니다.

### 페르소나와 자막바 (오버레이)
- **페르소나:** 자비스, 프라이데이, 업무 코치 중에서 고르면 말투, 목소리, HUD 테마가 함께 바뀝니다. 말투는 Gemini와 Ollama 엔진에만 적용됩니다.
- **자막바:** 화면 위쪽 가운데에 인식한 말, 답변, 실행 결과가 4초 동안 나타납니다.

### 실용 PC 명령
| 명령 | 예시 |
|---|---|
| 앱 실행 (허용 목록만) | "메모장 열어줘", "계산기 실행해줘", "크롬 켜줘" |
| 웹·유튜브 검색 | "유튜브에서 로파이 음악 검색해줘", "네이버에서 서울 날씨 검색" |
| 타이머 | "10분 타이머 맞춰줘", "30초 뒤에 라면 알람" |
| 내 기록 조회 | "오늘 지출 얼마야?", "이번 달 지출 합계 알려줘", "최근 메모 보여줘" |

- 앱 실행은 메모장, 계산기, 탐색기, 크롬, 엣지, VS Code, 터미널만 지원합니다. 그 밖의 명령은 실행하지 않습니다.

### 대화 기억 (멀티턴)
- 바로 앞의 대화를 기억해 후속 지시를 알아듣습니다.
  - 일정: "내일 오후 3시 팀 미팅 잡아줘" → "4시로 바꿔줘"
  - 지출: "점심 1만 5천원 결제" → "2만원으로 수정해줘"
- Gemini와 Ollama에도 최근 4턴의 대화를 함께 보냅니다.

### 글로벌 단축키 (Windows)
| 단축키 | 동작 |
|---|---|
| `Ctrl + Alt + Space` | 즉시 음성 인식 시작/중지 (다른 프로그램이 쓰고 있으면 `Ctrl + Alt + J`) |
| `Ctrl + Alt + W` | 호출어 대기 켜기/끄기 |

- 다른 프로그램이 이미 쓰는 단축키는 등록하지 않고, 화면과 로그에 안내만 남깁니다.

### 트레이·우클릭 메뉴
- 패널 열기/접기, 음성 인식, 호출어 대기
- 설정(마이크, STT, 엔진, 호출어)
- **Windows 시작 시 자동 실행**
  - 현재 사용자 레지스트리(`HKCU\...\Run`)에 등록하므로 관리자 권한이 필요 없습니다.
- **로그 폴더 열기**
  - `data/logs/app.log`는 1MB씩 3개까지 돌아가며 저장됩니다.
  - 콘솔이 없는 `.exe`에서 문제를 확인할 때 씁니다.
  - API 키는 로그에 기록되지 않습니다.

## Windows `.exe` 설치 (Python 설치 불필요)

1. 저장소의 **[Releases](https://github.com/ysyoo-s/YS_AI/releases)** 탭에서 최신 `VoiceAIAssistant.exe`를 다운로드합니다.
2. 원하는 폴더에 두고 더블클릭하면 데스크톱 오버레이가 실행됩니다. 데이터는 같은 폴더의 `data/`에 저장됩니다.
3. 부팅할 때 자동으로 켜려면, 트레이 아이콘 우클릭 → **Windows 시작 시 자동 실행**을 켭니다.

### 빌드 안내
- **자동 빌드:**
  - `main`에 푸시하면 GitHub Actions(`build-windows-exe.yml`)가 `.exe`를 빌드합니다. 결과는 **Actions → Build Windows EXE → Artifacts**에서 받을 수 있습니다.
  - `v*` 태그를 푸시하면 Releases에도 `.exe`가 자동으로 첨부됩니다.
- **직접 빌드:** Windows에서 `build_windows_exe.bat`을 실행하면 `dist\VoiceAIAssistant.exe`가 생성됩니다.

## 소스 코드로 실행하기

```bash
# 데스크톱 오버레이 (PySide6 필요)
pip install -r requirements-build.txt
python jarvis_overlay.py

# 로컬 웹 앱: Python 3 표준 라이브러리만으로 실행
python3 local_app.py
python3 local_app.py --window   # 네이티브 창 (pip install -r requirements-optional.txt)

# 간편 실행 스크립트 — Windows: run_local.bat / macOS·Linux: ./run_local.sh
```

### 스마트폰에서 원격 접속
```bash
python local_app.py --token <PIN>                  # 터널(Tailscale, cloudflared)로 접속할 때 (권장)
python local_app.py --host 0.0.0.0 --token <PIN>   # 같은 Wi-Fi에서 http://<PC 주소>:4173 으로 접속할 때
```

- **터널 연결:** `tailscale serve 4173` 또는 `cloudflared tunnel --url http://127.0.0.1:4173`을 실행하고 표시된 `https://` 주소로 접속합니다.
- **마이크:** 휴대폰 브라우저는 HTTPS에서만 마이크를 허용합니다. `http://` 주소로 접속하면 글자 입력만 쓸 수 있습니다.
- **토큰:** 접속하면 토큰을 한 번 입력합니다. API는 `X-YS-Token` 헤더로도 부를 수 있습니다. 인터넷에 공개되는 주소라면 6자리보다 긴 토큰을 쓰세요.
- **주의:** 토큰을 아는 사람은 기록을 보고 허용된 앱을 이 PC에서 실행할 수 있습니다. `http://`로 접속하면 토큰이 암호화되지 않으므로 믿을 수 있는 네트워크에서만 쓰세요.

### 로컬 Qwen3-TTS 음성 (선택)
- `POST /tts`에 `{"text", "lang"}`을 받아 WAV를 돌려주는 로컬 서버가 필요합니다. 기본 주소는 `http://127.0.0.1:8090/tts`입니다.
- 오버레이 설정 창의 "응답 목소리"에서 Qwen3-TTS를 고르고, 필요하면 서버 주소를 바꿉니다.
- 서버가 꺼져 있으면 edge-tts, 시스템 음성 순서로 자동 전환합니다.

## 프로젝트 구조

| 경로 | 내용 |
|---|---|
| `jarvis_overlay.py` | PySide6 플로팅 오버레이 (트레이, 단축키, 호출어, 타이머 알림) |
| `local_app.py` | 로컬 웹/네이티브 앱 서버와 API |
| `backend/judgment_engine.py` | 의도 판단 (로컬, Ollama, Gemini, 멀티턴) |
| `backend/wake_word.py` | 호출어 매칭, 상태 머신, openWakeWord 엔진, 공용 설정 |
| `backend/native_voice.py` | 마이크 녹음, STT, Windows TTS, 오프라인 호출어 리스너 |
| `backend/desktop_actions.py` | 허용 목록 앱 실행, 검색 URL, 타이머, 기록 조회 |
| `backend/storage.py` | SQLite와 파일 저장 |
| `backend/startup.py` | Windows 시작 프로그램 등록 |
| `backend/app_logging.py` | 회전 로그 |
| `src/`, `styles/`, `index.html` | 웹 UI |
| `tests/` | Node.js와 Python 테스트 |
| `voice_assistant.spec`, `build_windows_exe.bat` | `.exe` 빌드 설정 |

## 테스트 실행

```bash
npm test
```

변경 이력은 [CHANGELOG.md](CHANGELOG.md)를 참고하세요.
