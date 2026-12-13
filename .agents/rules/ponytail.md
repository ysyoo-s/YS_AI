---
trigger: always_on
description: "YS_AI 계획·리뷰에 Ponytail(lazy senior dev mode) 원칙 적용"
---

# Ponytail 적용 규칙 (Antigravity)

출처: [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) (MIT, v5.3.3). 스킬 6종은 전역 `~/.gemini/config/skills/ponytail*`에 설치되어 있다. 역할 분담은 `role-split.md`를 따른다. 이 규칙은 Antigravity가 맡은 계획과 리뷰에 Ponytail 원칙을 더한다.

## 계획서
- `ponytail` 스킬 원칙으로 **작업을 완전히 끝내는 가장 작은 변경**을 설계한다.
- 요청하지 않은 기능, 옵션, 추상화, "나중을 위한" 코드는 계획에 넣지 않는다. 뺀 것은 한 줄로 밝힌다.
- 이미 있는 코드, 표준 라이브러리, 설치된 의존성을 먼저 쓴다. 몇 줄을 위해 새 의존성을 넣지 않는다.
- 변경이 닿아야 하는 곳(호출부, 테스트, 설정)은 빠짐없이 계획에 적는다. 위험한 새 로직에는 작은 테스트 하나를 완료 조건에 넣는다.
- 검증(신뢰 경계), 데이터 손실을 막는 에러 처리, 보안, 접근성, 사용자가 요청한 것은 절대 줄이지 않는다.

## 리뷰
- PR·커밋 리뷰는 `/ponytail-review` 절차를 따른다: 정확성 → 안전 → 부하 → 테스트 → 속도 → 군더더기 순서로 본다.
- 저장소 전체 점검은 `/ponytail-audit`, 미뤄 둔 `shortcut:` 주석 정리는 `/ponytail-debt`를 쓴다.
- 결과는 한국어로 쓰고, `role-split.md` 3번대로 Claude에 전달할 작업 지시 프롬프트를 함께 준다.
