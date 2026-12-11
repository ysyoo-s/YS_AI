/**
 * Dual-mode Intent & Content Judgment Engine:
 * 1) Free local Korean rule/entity parser (works immediately offline with zero API key)
 * 2) Optional Google Gemini API (free tier, gemini-2.5-flash) for deep LLM reasoning
 */

export const INTENT_LABELS = {
  schedule: '일정 등록',
  memo: '메모 · 회의록',
  email: '메일 초안',
  expense: '지출 · 데이터 기록',
  multi_action: '복합 작업',
  question: '질문 · 확인',
};

export const URGENCY_LABELS = {
  high: '긴급',
  medium: '우선',
  normal: '보통',
};

/**
 * Resolve Korean relative date & time expressions into an ISO local datetime string.
 */
export function parseKoreanDateTime(text, baseDate = new Date()) {
  const target = new Date(baseDate.getTime());
  let matchedDate = false;
  let matchedTime = false;

  if (/모레/.test(text)) {
    target.setDate(target.getDate() + 2);
    matchedDate = true;
  } else if (/내일/.test(text)) {
    target.setDate(target.getDate() + 1);
    matchedDate = true;
  } else if (/오늘/.test(text)) {
    matchedDate = true;
  } else if (/다음\s*주/.test(text)) {
    target.setDate(target.getDate() + 7);
    matchedDate = true;
  }

  const monthDayMatch = text.match(/(\d{1,2})\s*월\s*(\d{1,2})\s*일/);
  if (monthDayMatch) {
    const month = parseInt(monthDayMatch[1], 10) - 1;
    const day = parseInt(monthDayMatch[2], 10);
    target.setMonth(month, day);
    matchedDate = true;
  }

  const timeMatch = text.match(/(오전|오후|저녁|아침|밤)?\s*(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분|\s*(반))?/);
  if (timeMatch) {
    const meridiem = timeMatch[1] || '';
    let hour = parseInt(timeMatch[2], 10);
    const minute = timeMatch[4] === '반' ? 30 : timeMatch[3] ? parseInt(timeMatch[3], 10) : 0;

    if (/(오후|저녁|밤)/.test(meridiem) && hour < 12) {
      hour += 12;
    } else if (/(오전|아침)/.test(meridiem) && hour === 12) {
      hour = 0;
    }

    target.setHours(hour, minute, 0, 0);
    matchedTime = true;
  } else if (matchedDate) {
    target.setHours(10, 0, 0, 0);
  }

  const pad = (n) => String(n).padStart(2, '0');
  const isoLocal = `${target.getFullYear()}-${pad(target.getMonth() + 1)}-${pad(target.getDate())}T${pad(target.getHours())}:${pad(target.getMinutes())}:00`;
  const display = `${target.getFullYear()}.${pad(target.getMonth() + 1)}.${pad(target.getDate())} ${pad(target.getHours())}:${pad(target.getMinutes())}`;

  return {
    matched: matchedDate || matchedTime,
    isoLocal,
    display,
  };
}

/**
 * Parse Korean currency amounts such as "15,000원", "3만 5천원", "2만원".
 */
export function parseKoreanAmount(text) {
  const manCheon = text.match(/(\d+)\s*만\s*(?:(\d+)\s*천)?\s*원/);
  if (manCheon) {
    const man = parseInt(manCheon[1], 10) * 10000;
    const cheon = manCheon[2] ? parseInt(manCheon[2], 10) * 1000 : 0;
    return man + cheon;
  }

  const cheonOnly = text.match(/(\d+)\s*천\s*원/);
  if (cheonOnly) {
    return parseInt(cheonOnly[1], 10) * 1000;
  }

  const plain = text.match(/(\d[\d,]*)\s*원/);
  if (plain) {
    return parseInt(plain[1].replace(/,/g, ''), 10);
  }

  return null;
}

/**
 * Local zero-cost Korean intent & content judgment engine.
 */
export function judgeLocally(transcript, baseDate = new Date()) {
  const text = (transcript || '').trim();
  const actions = [];
  const reasons = [];

  const hasUrgent = /(긴급|급해|당장|바로|장애|오류|중요|마감|빨리)/.test(text);
  const hasMedium = /(오늘\s*안|잊지\s*말|꼭|확인해)/.test(text);
  const urgency = hasUrgent ? 'high' : hasMedium ? 'medium' : 'normal';

  const dateInfo = parseKoreanDateTime(text, baseDate);
  const amount = parseKoreanAmount(text);

  const isSchedule =
    /(일정|미팅|회의\s*잡|약속|예약|리마인더|캘린더|만나|잡아줘|등록해)/.test(text) ||
    (dateInfo.matched && /(시|회의|미팅|병원|점심|저녁|출장|발표)/.test(text));

  const isMemo = /(회의록|메모|정리해|요약해|기록해|템플릿|문서|아이디어)/.test(text);
  const isEmail = /(메일|이메일|답장|회신|발송|보내줘)/.test(text);
  const isExpense =
    amount !== null || /(지출|결제|가계부|비용|영수증|시트|매출|정산)/.test(text);

  if (isSchedule) {
    const cleanTitle =
      text
        .replace(/(오늘|내일|모레|다음\s*주)/g, '')
        .replace(/(\d{1,2}\s*월\s*\d{1,2}\s*일)/g, '')
        .replace(/(오전|오후|저녁|아침|밤)?\s*\d{1,2}\s*시(\s*\d{1,2}\s*분|\s*반)?/g, '')
        .replace(/(에|쯤|으로|일정|캘린더|등록해줘|잡아줘|추가해줘|잡아야\s*해|그리고.*$)/g, '')
        .trim() || '새 일정';

    actions.push({
      id: `act_cal_${Date.now()}`,
      type: 'calendar_create',
      plugin: 'Google Calendar',
      title: cleanTitle.slice(0, 40),
      detail: dateInfo.display,
      payload: {
        title: cleanTitle.slice(0, 40),
        datetime: dateInfo.isoLocal,
        description: text,
      },
    });
    reasons.push(`시간/일정 표현(${dateInfo.display})이 감지되어 캘린더 등록을 제안했습니다.`);
  }

  if (isMemo) {
    const docTitle = text.includes('회의록')
      ? '음성 회의록 정리'
      : text.includes('아이디어')
        ? '아이디어 메모'
        : '음성 메모 정리';

    actions.push({
      id: `act_doc_${Date.now() + 1}`,
      type: 'doc_create',
      plugin: 'Google Docs / Markdown',
      title: docTitle,
      detail: '구조화된 마크다운 문서로 저장 및 복사',
      payload: {
        title: docTitle,
        content: text,
        createdAt: dateInfo.display,
      },
    });
    reasons.push('기록·문서화 의도가 감지되어 문서 정리 액션을 구성했습니다.');
  }

  if (isEmail) {
    const recipientMatch = text.match(/([가-힣a-zA-Z0-9._-]+)(?:님|팀장|대리|과장|대표)?에게/);
    const recipient = recipientMatch ? recipientMatch[1] : '수신자 미지정';
    actions.push({
      id: `act_mail_${Date.now() + 2}`,
      type: 'email_draft',
      plugin: 'Gmail',
      title: `${recipient} 앞 메일 초안`,
      detail: 'Gmail 작성 화면으로 초안 열기',
      payload: {
        to: '',
        subject: `[비서 초안] ${text.slice(0, 28)}`,
        body: `안녕하세요,\n\n${text}\n\n확인 부탁드립니다.`,
      },
    });
    reasons.push('메일 발송/답장 요청이 감지되어 Gmail 초안 생성을 준비했습니다.');
  }

  if (isExpense) {
    actions.push({
      id: `act_sheet_${Date.now() + 3}`,
      type: 'sheet_append',
      plugin: 'Google Sheets / CSV',
      title: amount !== null ? `${amount.toLocaleString('ko-KR')}원 기록` : '데이터 행 기록',
      detail: 'CSV 행으로 내보내기 (Google Sheets 호환)',
      payload: {
        date: dateInfo.isoLocal.slice(0, 10),
        category: /(커피|식사|점심|저녁|밥)/.test(text) ? '식비' : /(택시|교통|버스|지하철)/.test(text) ? '교통비' : '일반',
        amount: amount ?? 0,
        memo: text,
      },
    });
    reasons.push(
      amount !== null
        ? `금액(${amount.toLocaleString('ko-KR')}원)과 기록 의도가 감지되어 시트 행 추가를 제안했습니다.`
        : '데이터 기록 의도가 감지되어 시트 행 추가를 제안했습니다.'
    );
  }

  let intent = 'question';
  if (actions.length > 1) {
    intent = 'multi_action';
  } else if (isSchedule) {
    intent = 'schedule';
  } else if (isMemo) {
    intent = 'memo';
  } else if (isEmail) {
    intent = 'email';
  } else if (isExpense) {
    intent = 'expense';
  } else {
    reasons.push('특정 외부 도구 실행보다는 일반 질문·확인 발화로 판단했습니다.');
  }

  const confidence = actions.length > 0 ? Math.min(0.96, 0.84 + actions.length * 0.04) : 0.78;
  const summary =
    actions.length > 0
      ? actions.map((a) => `[${a.plugin}] ${a.title}`).join(' + ')
      : `일반 발화 분석: "${text.slice(0, 48)}${text.length > 48 ? '…' : ''}"`;

  const replyText =
    actions.length > 0
      ? `${actions.map((a) => a.title).join(', ')} 작업을 준비했습니다. 아래 카드에서 확인 후 실행해 주세요.`
      : "죄송해요, 방금 말씀하신 내용을 정확히 이해하지 못했어요. '유튜브 켜줘', '10분 타이머'처럼 말씀해 주시면 바로 도와드릴게요.";

  return {
    engine: 'local',
    transcript: text,
    intent,
    intentLabel: INTENT_LABELS[intent] || intent,
    urgency,
    urgencyLabel: URGENCY_LABELS[urgency],
    confidence,
    summary,
    reasoning: reasons.join(' '),
    reply_text: replyText,
    actions,
    timestamp: new Date().toISOString(),
  };
}

/**
 * Optional Google Gemini API (free tier) judgment with graceful fallback to local engine.
 */
export async function judgeUtterance(transcript, { geminiApiKey } = {}) {
  const trimmed = (transcript || '').trim();
  if (!trimmed) {
    throw new Error('분석할 발화 내용이 비어 있습니다.');
  }

  if (!geminiApiKey) {
    return judgeLocally(trimmed);
  }

  const prompt = `당신은 한국어 음성 비서의 내용 판단 엔진입니다.
사용자의 음성 발화를 분석해 아래 JSON 형식만 출력하세요. 마크다운 코드블록 없이 순수 JSON만 반환합니다.

허용 intent 값: "schedule" | "memo" | "email" | "expense" | "multi_action" | "question"
허용 urgency 값: "high" | "medium" | "normal"
허용 action.type 값: "calendar_create" | "doc_create" | "email_draft" | "sheet_append"

JSON 스키마:
{
  "intent": "schedule",
  "urgency": "normal",
  "confidence": 0.92,
  "summary": "한 줄 요약",
  "reasoning": "판단 근거 한두 문장",
  "reply_text": "사용자에게 들려줄 자연스러운 한국어 확인 응답",
  "actions": [
    {
      "type": "calendar_create",
      "plugin": "Google Calendar",
      "title": "일정 제목",
      "detail": "시간 또는 요약",
      "payload": { "title": "일정 제목", "datetime": "YYYY-MM-DDTHH:mm:00", "description": "원문" }
    }
  ]
}

현재 시각: ${new Date().toISOString()}
사용자 발화: "${trimmed}"`;

  try {
    const url = `https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=${encodeURIComponent(geminiApiKey)}`;
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        contents: [{ parts: [{ text: prompt }] }],
        generationConfig: {
          temperature: 0.2,
          responseMimeType: 'application/json',
        },
      }),
    });

    if (!response.ok) {
      throw new Error(`Gemini API HTTP ${response.status}`);
    }

    const data = await response.json();
    const rawText = data?.candidates?.[0]?.content?.parts?.[0]?.text;
    if (!rawText) throw new Error('Empty Gemini response');

    const parsed = JSON.parse(rawText);
    const normalizedActions = Array.isArray(parsed.actions)
      ? parsed.actions.map((a, idx) => ({
          id: `act_gem_${Date.now()}_${idx}`,
          type: a.type || 'doc_create',
          plugin: a.plugin || 'Assistant Action',
          title: a.title || '작업 실행',
          detail: a.detail || '',
          payload: a.payload || {},
        }))
      : [];

    const intent = parsed.intent || 'question';
    const urgency = parsed.urgency || 'normal';

    return {
      engine: 'gemini',
      transcript: trimmed,
      intent,
      intentLabel: INTENT_LABELS[intent] || intent,
      urgency,
      urgencyLabel: URGENCY_LABELS[urgency] || urgency,
      confidence: typeof parsed.confidence === 'number' ? parsed.confidence : 0.9,
      summary: parsed.summary || trimmed,
      reasoning: parsed.reasoning || 'Gemini 모델이 발화 문맥을 분석했습니다.',
      reply_text: parsed.reply_text || '분석을 완료했습니다.',
      actions: normalizedActions,
      timestamp: new Date().toISOString(),
    };
  } catch (err) {
    const fallback = judgeLocally(trimmed);
    fallback.reasoning = `${fallback.reasoning} (Gemini 호출 실패로 로컬 엔진 사용: ${err.message})`;
    return fallback;
  }
}
