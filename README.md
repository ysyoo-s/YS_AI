# Voice AI Assistant (음성 인식 & 내용 판단 AI 비서)

말하는 음성을 실시간으로 듣고, 발화의 **의도·요약·긴급도·실행 액션**을 판단해 무료 플러그인(Google Calendar, Gmail, Docs/Markdown, Sheets/CSV)과 연동하는 웹 기반 AI 음성 비서입니다.

## 주요 기능

- **실시간 음성 인식 (STT)**: 브라우저 내장 Web Speech API(`ko-KR`) 기반 실시간 한국어 음성 인식 및 파형 시각화
- **이중 내용 판단 엔진**:
  - **로컬 즉시 판단 엔진 (기본 내장, 무료/오프라인)**: API 키 없이도 한국어 발화에서 일정·회의록·메일·지출/데이터·질문 의도와 날짜/금액/긴급도를 구조화하여 판단
  - **Google Gemini API 연동 (선택, 무료 티어)**: 설정에서 Gemini API 키를 입력하면 `gemini-2.5-flash` 모델로 고도화된 문맥 판단 수행
- **Human-in-the-Loop 액션 카드**: 판단 결과를 먼저 카드로 확인하고 원클릭으로 실행 (Google Calendar 일정 등록, Gmail 초안 열기, Markdown 회의록 다운로드, CSV 시트 내보내기)
- **음성 답변 (TTS)**: 판단 결과와 확인 질문을 한국어 음성으로 읽어주기

## 실행 방법

```bash
npm run dev
# 브라우저에서 http://localhost:4173 접속
```

## 테스트 실행

```bash
npm test
```

## 프로젝트 구조

```text
voice-ai-assistant/
├── index.html          # 메인 애플리케이션 UI
├── styles/
│   └── main.css        # 디자인 시스템 및 반응형 스타일
├── src/
│   ├── app.js          # UI 상태 관리 및 이벤트 컨트롤러
│   ├── voice.js        # Web Speech API (STT/TTS) 및 오디오 파형
│   ├── judgment.js     # 의도 분류 및 내용 판단 엔진 (로컬 + Gemini API)
│   └── plugins.js      # 무료 플러그인 액션 어댑터 (Calendar/Gmail/Docs/Sheets)
└── tests/
    └── judgment.test.mjs # 판단 엔진 단위 테스트
```
