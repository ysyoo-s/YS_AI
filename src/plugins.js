/**
 * Free Plugin Action Adapters:
 * - Google Calendar (quick-add web URL + .ics file fallback)
 * - Gmail (compose web URL)
 * - Google Docs / Markdown (download .md + clipboard copy)
 * - Google Sheets / CSV (download .csv row)
 */

function toGoogleCalendarDates(isoLocal) {
  const start = isoLocal ? new Date(isoLocal) : new Date(Date.now() + 3600 * 1000);
  const safeStart = Number.isNaN(start.getTime()) ? new Date() : start;
  const end = new Date(safeStart.getTime() + 60 * 60 * 1000);

  const fmt = (d) =>
    d
      .toISOString()
      .replace(/[-:]/g, '')
      .replace(/\.\d{3}Z$/, 'Z');

  return `${fmt(safeStart)}/${fmt(end)}`;
}

function downloadBlob(filename, content, mimeType) {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const SEARCH_URLS = {
  google: 'https://www.google.com/search?q=',
  youtube: 'https://www.youtube.com/results?search_query=',
  naver: 'https://search.naver.com/search.naver?query=',
};

/** Same encoding as backend build_search_url (quote_plus): spaces become '+'. */
export function buildSearchUrl(query, engine = 'google') {
  const base = SEARCH_URLS[engine] || SEARCH_URLS.google;
  return base + encodeURIComponent(String(query || '').trim()).replace(/%20/g, '+');
}

/** Same allowlist as backend ALLOWED_SITES: web_open never opens anything else. */
export const ALLOWED_SITE_URLS = {
  youtube: 'https://www.youtube.com',
  naver: 'https://www.naver.com',
  google: 'https://www.google.com',
  gmail: 'https://mail.google.com',
  calendar: 'https://calendar.google.com',
  github: 'https://github.com',
  notion: 'https://www.notion.so',
  chatgpt: 'https://chatgpt.com',
};

/** Resolve a site key or an exact allowlisted URL to its URL, else null. */
export function resolveAllowedSiteUrl(site) {
  if (typeof site !== 'string') return null;
  const value = site.trim().toLowerCase();
  if (Object.prototype.hasOwnProperty.call(ALLOWED_SITE_URLS, value)) return ALLOWED_SITE_URLS[value];
  const candidate = value.replace(/\/+$/, '');
  return Object.values(ALLOWED_SITE_URLS).find((url) => url === candidate) || null;
}

/** Actions that only the local Python backend can run (apps, timers, local records). */
export const LOCAL_ONLY_ACTIONS = ['app_launch', 'timer_set', 'query_history'];

async function postExecute(action) {
  const resp = await fetch('/api/execute', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action }),
  });
  let data = {};
  try {
    data = await resp.json();
  } catch {
    data = {};
  }
  return { ok: resp.ok && data.ok !== false, data };
}

export async function executePluginAction(action, { useLocalBackend = false } = {}) {
  const payload = action.payload || {};

  if (action.type === 'web_search') {
    // Open the tab synchronously (inside the click) so popup blockers allow it.
    const url = payload.url || buildSearchUrl(payload.query, payload.engine);
    window.open(url, '_blank', 'noopener,noreferrer');
    return { ok: true, message: '새 탭에서 검색 결과를 열었습니다.' };
  }

  if (action.type === 'web_open') {
    // Only allowlisted homepages; a tampered payload.url is never opened.
    const url = resolveAllowedSiteUrl(payload.site) || resolveAllowedSiteUrl(payload.url);
    if (!url) {
      return { ok: false, message: '허용되지 않은 사이트입니다.' };
    }
    window.open(url, '_blank', 'noopener,noreferrer');
    return { ok: true, message: '새 탭에서 사이트를 열었습니다.' };
  }

  if (LOCAL_ONLY_ACTIONS.includes(action.type)) {
    if (!useLocalBackend) {
      return {
        ok: false,
        message: '이 작업은 로컬 앱(local_app.py / .exe)으로 실행했을 때만 사용할 수 있습니다.',
      };
    }
    try {
      const { ok, data } = await postExecute(action);
      return {
        ok,
        message: data.message || data.error || (ok ? '작업을 처리했습니다.' : '작업을 처리하지 못했습니다.'),
        timer: data.timer,
        items: data.items,
        summary: data.summary,
      };
    } catch (err) {
      return { ok: false, message: `로컬 백엔드 연결 실패: ${err.message}` };
    }
  }

  if (useLocalBackend && ['doc_create', 'sheet_append', 'calendar_create'].includes(action.type)) {
    try {
      const resp = await fetch('/api/execute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      if (resp.ok) {
        const data = await resp.json();
        if (action.type === 'calendar_create') {
          const dates = toGoogleCalendarDates(payload.datetime);
          const params = new URLSearchParams({
            action: 'TEMPLATE',
            text: payload.title || action.title || '새 일정',
            dates,
            details: payload.description || '',
          });
          window.open(`https://calendar.google.com/calendar/render?${params.toString()}`, '_blank', 'noopener,noreferrer');
        }
        return { ok: true, message: data.message || '로컬 파일로 저장했습니다.', savedPath: data.savedPath };
      }
    } catch {
      // Fall through to browser-only export if backend is unavailable.
    }
  }

  switch (action.type) {
    case 'calendar_create': {
      const dates = toGoogleCalendarDates(payload.datetime);
      const params = new URLSearchParams({
        action: 'TEMPLATE',
        text: payload.title || action.title || '새 일정',
        dates,
        details: payload.description || '',
      });
      const url = `https://calendar.google.com/calendar/render?${params.toString()}`;
      window.open(url, '_blank', 'noopener,noreferrer');
      return { ok: true, message: 'Google Calendar 일정 등록 창을 열었습니다.' };
    }

    case 'email_draft': {
      const params = new URLSearchParams({
        view: 'cm',
        fs: '1',
        to: payload.to || '',
        su: payload.subject || action.title || '메일 초안',
        body: payload.body || '',
      });
      const url = `https://mail.google.com/mail/?${params.toString()}`;
      window.open(url, '_blank', 'noopener,noreferrer');
      return { ok: true, message: 'Gmail 작성 화면으로 초안을 열었습니다.' };
    }

    case 'doc_create': {
      const title = payload.title || action.title || '음성 메모';
      const md = `# ${title}\n\n- 작성 시각: ${payload.createdAt || new Date().toLocaleString('ko-KR')}\n\n## 원문 발화\n\n${payload.content || ''}\n`;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(md);
        } catch {
          // Clipboard may be blocked in some contexts; proceed with file download.
        }
      }
      downloadBlob(`${title.replace(/\s+/g, '_')}.md`, md, 'text/markdown;charset=utf-8');
      return { ok: true, message: '마크다운 문서를 다운로드하고 클립보드에 복사했습니다.' };
    }

    case 'sheet_append': {
      const date = payload.date || new Date().toISOString().slice(0, 10);
      const category = (payload.category || '일반').replace(/,/g, ' ');
      const amount = payload.amount ?? 0;
      const memo = (payload.memo || '').replace(/"/g, '""');
      const csv = `\uFEFF날짜,분류,금액,내용\n${date},${category},${amount},"${memo}"\n`;
      downloadBlob(`voice_log_${date}.csv`, csv, 'text/csv;charset=utf-8');
      return { ok: true, message: 'Google Sheets 호환 CSV 파일을 내보냈습니다.' };
    }

    default:
      return { ok: true, message: '작업을 완료했습니다.' };
  }
}
