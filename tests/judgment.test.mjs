import test from 'node:test';
import assert from 'node:assert/strict';
import { judgeLocally, parseKoreanAmount, parseKoreanDateTime } from '../src/judgment.js';

test('parseKoreanDateTime resolves relative day and afternoon time', () => {
  const base = new Date('2026-12-10T09:00:00');
  const parsed = parseKoreanDateTime('내일 오후 3시 반에 팀 미팅', base);
  assert.equal(parsed.matched, true);
  assert.equal(parsed.isoLocal, '2026-12-11T15:30:00');
});

test('parseKoreanAmount parses Korean man/cheon and comma formats', () => {
  assert.equal(parseKoreanAmount('점심 1만 5천원 결제'), 15000);
  assert.equal(parseKoreanAmount('택시비 8천원'), 8000);
  assert.equal(parseKoreanAmount('커피 4,500원 지출'), 4500);
  assert.equal(parseKoreanAmount('금액 없음'), null);
});

test('judgeLocally detects multi-action schedule + meeting doc', () => {
  const base = new Date('2026-12-10T09:00:00');
  const res = judgeLocally(
    '내일 오후 3시에 팀 디자인 미팅 일정 잡아주고 회의록 템플릿도 만들어줘',
    base
  );
  assert.equal(res.intent, 'multi_action');
  assert.equal(res.actions.length, 2);
  assert.equal(res.actions[0].type, 'calendar_create');
  assert.equal(res.actions[1].type, 'doc_create');
});

test('judgeLocally detects high urgency and email draft', () => {
  const res = judgeLocally('긴급! 김팀장에게 장애 복구 메일 초안 바로 보내줘');
  assert.equal(res.urgency, 'high');
  assert.equal(res.intent, 'email');
  assert.equal(res.actions[0].type, 'email_draft');
  assert.match(res.actions[0].title, /김팀장/);
});

test('judgeLocally detects expense sheet logging', () => {
  const res = judgeLocally('오늘 점심 식사 1만 5천원 결제 가계부 시트에 기록해줘');
  assert.equal(res.actions.some((a) => a.type === 'sheet_append'), true);
  const sheetAction = res.actions.find((a) => a.type === 'sheet_append');
  assert.equal(sheetAction.payload.amount, 15000);
  assert.equal(sheetAction.payload.category, '식비');
});
