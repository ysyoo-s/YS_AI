# CLAUDE.md

이 저장소는 **Claude와 Antigravity가 역할을 나눠** 작업한다.

| 담당 | 역할 |
| --- | --- |
| **Claude** | 코드 구현 (작성·수정·리팩터링), 구현 단위 커밋 |
| **Antigravity** | 계획서·설계, 테스트 시나리오 작성과 실행, 리뷰, GitHub 이슈·PR 관리 |

Antigravity 쪽 규칙은 사용자 PC의 `~/.gemini/config/GEMINI.md`에 있다.

## Claude 작업 원칙

1. **계획서 기준으로 구현한다.**
   - Antigravity가 작성한 구현 계획서·작업 지시서가 있으면 그것을 기준으로 삼는다.
   - 계획서가 정한 수정 대상 파일, 엣지 케이스, 완료 조건 안에서 작업한다.
   - 계획을 벗어나야 하거나 계획이 현재 코드와 맞지 않으면, 바로 고치지 말고 먼저 사용자에게 알린다.
   - 계획서 없이 받은 작은 요청은 그대로 처리하되, 큰 기능이면 Antigravity에서 계획을 먼저 세우도록 제안한다.
2. **테스트·검증은 Antigravity에 넘긴다.**
   - 구현 후 최소한의 동작 확인(문법 오류, 기존 테스트가 깨지지 않는지)만 한다: `npm test`
   - 테스트 시나리오 작성, 최종 검증, PR 리뷰는 Antigravity가 맡는다.
   - 작업이 끝나면 무엇을 바꿨는지, Antigravity가 무엇을 검증하면 되는지 짧게 정리해 남긴다.
3. **커밋을 추적 가능하게 남긴다.**
   - 커밋 메시지에 구현한 계획(계획서 제목, 이슈 번호 등)을 적는다.
   - 하나의 계획 단계는 하나의 커밋(또는 하나의 브랜치/PR)으로 묶는다.
4. **기능마다 브랜치를 쓴다.**
   - `main`에 직접 커밋하지 않는다. 작업마다 최신 `main`에서 브랜치를 만든다 (예: `feat/wake-word-phase2`, `fix/tts-delay`, `docs/...`).
   - 작업이 끝나면 브랜치를 푸시하고 PR을 연다. 리뷰·테스트·머지 판단은 Antigravity와 사용자가 한다.
   - PR 설명에 구현한 계획과 Antigravity가 검증할 항목을 적는다.
5. **충돌을 피한다.**
   - 같은 로컬 저장소를 Antigravity와 함께 쓰므로, 작업 전 `git status`와 최신 `main` 동기화 상태를 확인한다.
   - Antigravity가 테스트·리뷰 중일 때는 같은 폴더에서 브랜치를 바꾸거나 파일을 고치지 않는다.
   - 내 작업과 관계없는 로컬 변경은 건드리지 않는다.
6. **Ponytail 원칙으로 구현한다.**
   - 출처: [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) (MIT, v5.3.3). 스킬 6종은 전역 `~/.claude/skills/ponytail*`에 설치되어 있다.
   - 코드를 작성·수정할 때는 `ponytail` 스킬(full 레벨) 원칙을 따른다: 작업을 완전히 끝내는 가장 작은 변경, 요청하지 않은 기능·옵션·추상화 금지, 기존 코드·표준 라이브러리·설치된 의존성 우선, 위험한 새 로직에는 작은 테스트 하나.
   - 검증(신뢰 경계), 데이터 손실을 막는 에러 처리, 보안, 접근성, 사용자가 요청한 것은 절대 줄이지 않는다.
   - 계획서가 정한 범위가 Ponytail보다 우선한다. 계획서의 항목을 Ponytail 이유로 빼야 할 것 같으면, 빼지 말고 사용자에게 먼저 알린다.
   - 알려진 한계가 있는 지름길은 `shortcut: <한계>, <업그레이드 시점>` 주석으로 남긴다.

## 프로젝트 메모

- 실행: `python3 local_app.py` (창 모드: `--window`), 오버레이: `python jarvis_overlay.py`
- 테스트: `npm test` (Node `tests/*.test.mjs` + Python `unittest`)
- 구조: `backend/` (Python 판단 엔진·음성·저장소·호출어), `src/` (프론트엔드 JS), `tests/`
