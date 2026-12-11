# Changelog

이 프로젝트의 주요 변경 사항을 기록합니다. 형식은 [Keep a Changelog](https://keepachangelog.com/ko/1.1.0/)를 따르고, 버전은 [Semantic Versioning](https://semver.org/lang/ko/)을 따릅니다.

## [2.2.0] - 2026-12-12

통합 업그레이드 계획안(`ys_ai_openjavis_unified_plan.md`) **PR 1 (백엔드 코어 + 완전 PC 제어)** 반영.

### Added
- **영구 대화 검색**: `LocalStorage.search_history(keyword, period, limit)` 추가 및 `query_history` 연동
- **페르소나 3종 (`backend/personas.py`)**: `jarvis` / `friday` / `coach` 정의 및 LLM 프롬프트 연동
- **듀얼 LLM 라우팅**: `choose_gemini_thinking_level()`로 일반 발화는 `minimal`, 분석/설계/긴 요청은 `low` 자동 분기
- **완전한 Windows PC 제어 확장 (`backend/pc_control.py`, `backend/desktop_actions.py`)**:
  - 구어체 `"창 닫기"`, `"이거 닫아"` 패턴 보강 및 Gemini 프롬프트 PC 제어 안내 동기화
  - 창 최대화·좌우 분할, 탭 제어(새 탭·닫기·복구·전환), 브라우저 뒤로/앞으로/새로고침, 복사·붙여넣기·실행취소·전체선택·엔터·스크린샷 등 17종 추가
  - 허용 앱 8종 추가(작업 관리자, 그림판, 엑셀, 워드, 파워포인트, 카카오톡, 디스코드, 스포티파이)
- **단위 테스트**: `tests/test_unified_core.py` 추가

## [1.0.0] - 2026-12-11

첫 공식 릴리즈입니다. Windows `.exe`는 GitHub Releases로 배포합니다.

### Added

- **호출어 (Wake Word)**
  - **Phase 1:** 한국어 퍼지 매칭과 호출어 상태 머신을 추가했습니다.
  - **Phase 2:** 다음 기능을 추가했습니다.
    - 설정을 SQLite에 저장하고 API(`/api/wake-word/*`)로 다룹니다.
    - 오버레이와 웹 UI에서 대기 루프를 돌립니다.
    - 비서가 말하는 동안 자기 목소리에 반응하지 않습니다.
  - **Phase 3:** 다음 기능을 추가했습니다.
    - openWakeWord 오프라인 ONNX 엔진(선택 설치)을 쓸 수 있고, 설치하지 않았으면 기존 방식으로 자동 전환됩니다.
    - 2초 분량의 프리롤 링 버퍼를 둡니다.
    - 에러가 나면 대기 루프를 다시 시작하며, 실패가 이어지면 재시도 간격을 늘립니다.
- **실용 PC 명령**
  - 허용 목록에 있는 앱만 실행합니다.
  - Google, YouTube, 네이버 검색을 지원합니다.
  - 타이머를 맞추면 완료 알림과 음성으로 알려줍니다.
  - 지출, 메모, 판단 기록을 조회합니다(`/api/execute`, `/api/timers`).
- **글로벌 단축키 (Windows)**
  - `Ctrl+Alt+Space`: 즉시 음성 인식
  - `Ctrl+Alt+W`: 호출어 대기 켜기/끄기
- **멀티턴 대화 기억**
  - 최근 4턴의 대화를 맥락으로 씁니다.
  - 일정 시간과 지출 금액을 후속 지시로 바꿀 수 있습니다("4시로 바꿔줘", "2만원으로 수정해줘").
  - LLM 프롬프트에도 이 맥락을 넣습니다.
- **웹과 오버레이 호출어 설정 통합**
  - SQLite 설정을 단일 원천으로 씁니다.
  - 기존 `config.json` 설정은 한 번 자동으로 옮겨집니다.
- **Windows 시작 시 자동 실행 토글**: 트레이와 우클릭 메뉴에서 켜고 끕니다. `HKCU\...\Run`에 등록하므로 관리자 권한이 필요 없습니다.
- **회전 로그 파일**
  - `data/logs/app.log`에 저장합니다(1MB × 3, UTF-8).
  - API 키와 토큰은 로그에 남기지 않도록 가립니다.
  - "로그 폴더 열기" 메뉴를 추가했습니다.
- `/api/health` 응답에 `version`을 추가했습니다.
- 테스트와 CI를 추가했습니다: GitHub Actions에서 Ubuntu와 Windows 테스트를 돌립니다.

### Changed

- `package.json` 버전을 `1.0.0`으로 올렸습니다.
- README에 v1.0.0 기능, 단축키, 설치 안내를 정리했습니다.
