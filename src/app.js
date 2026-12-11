import { VoiceController, isSpeechRecognitionSupported, speakKorean } from './voice.js';
import { judgeUtterance } from './judgment.js';
import { executePluginAction } from './plugins.js';

const STORAGE_KEYS = {
  HISTORY: 'voice_assistant_history_v1',
  GEMINI_KEY: 'voice_assistant_gemini_key_v1',
  ENGINE_MODE: 'voice_assistant_engine_mode_v1',
  OLLAMA_MODEL: 'voice_assistant_ollama_model_v1',
  TTS_ENABLED: 'voice_assistant_tts_v1',
};

const SAMPLE_UTTERANCES = [
  '내일 오후 3시에 팀 디자인 미팅 일정 잡아주고 회의록 템플릿도 만들어줘',
  '김팀장에게 오늘 배포 완료했다고 메일 초안 보내줘',
  '오늘 점심 식사 1만 5천원 결제 가계부 시트에 기록해줘',
  '긴급! 결제 서버 오류 발생해서 바로 장애 대응 회의록 정리해줘',
];

const state = {
  localBackend: false,
  ollamaAvailable: false,
  currentJudgment: null,
  completedActionIds: new Set(),
  history: loadLocalHistory(),
  engineMode: localStorage.getItem(STORAGE_KEYS.ENGINE_MODE) || 'local',
  ollamaModel: localStorage.getItem(STORAGE_KEYS.OLLAMA_MODEL) || 'gemma3',
  geminiApiKey: localStorage.getItem(STORAGE_KEYS.GEMINI_KEY) || '',
  ttsEnabled: localStorage.getItem(STORAGE_KEYS.TTS_ENABLED) !== 'false',
};

function loadLocalHistory() {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEYS.HISTORY) || '[]');
  } catch {
    return [];
  }
}

function saveLocalHistory() {
  try {
    localStorage.setItem(STORAGE_KEYS.HISTORY, JSON.stringify(state.history.slice(0, 30)));
  } catch {
    // Ignore storage quota errors
  }
}

const el = {
  jarvisOrb: document.getElementById('jarvis-orb'),
  hudClock: document.getElementById('hud-clock'),
  micBtn: document.getElementById('mic-btn'),
  micStatus: document.getElementById('mic-status'),
  micHint: document.getElementById('mic-hint'),
  waveform: document.getElementById('waveform-canvas'),
  transcriptInput: document.getElementById('transcript-input'),
  analyzeBtn: document.getElementById('analyze-btn'),
  sampleList: document.getElementById('sample-list'),
  judgmentContainer: document.getElementById('judgment-container'),
  historyList: document.getElementById('history-list'),
  clearHistoryBtn: document.getElementById('clear-history-btn'),
  ttsToggleBtn: document.getElementById('tts-toggle-btn'),
  settingsBtn: document.getElementById('settings-btn'),
  settingsModal: document.getElementById('settings-modal'),
  closeModalBtn: document.getElementById('close-modal-btn'),
  saveSettingsBtn: document.getElementById('save-settings-btn'),
  engineModeSelect: document.getElementById('engine-mode-select'),
  ollamaModelInput: document.getElementById('ollama-model-input'),
  geminiKeyInput: document.getElementById('gemini-key-input'),
  engineLabel: document.getElementById('engine-label'),
  toast: document.getElementById('toast'),
};

let toastTimer = null;
function showToast(message) {
  el.toast.textContent = message;
  el.toast.classList.add('is-visible');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.toast.classList.remove('is-visible');
  }, 2800);
}

function updateEngineBadge() {
  const prefix = state.localBackend ? '로컬 앱 · ' : '';
  if (state.engineMode === 'gemini' && state.geminiApiKey) {
    el.engineLabel.textContent = `${prefix}Gemini 2.5 Flash (무료 API)`;
  } else if (state.engineMode === 'ollama') {
    el.engineLabel.textContent = `${prefix}Ollama (${state.ollamaModel})`;
  } else {
    el.engineLabel.textContent = state.localBackend
      ? '로컬 앱 (Python · SQLite)'
      : '로컬 한국어 판단 엔진 (무료)';
  }
}

function updateTtsButton() {
  el.ttsToggleBtn.textContent = state.ttsEnabled ? '음성 답변: 켜짐' : '음성 답변: 꺼짐';
  el.ttsToggleBtn.setAttribute('aria-pressed', String(state.ttsEnabled));
}

function renderSamples() {
  el.sampleList.innerHTML = '';
  SAMPLE_UTTERANCES.forEach((sample, index) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = `sample-btn-${index + 1}`;
    btn.className = 'sample-chip';
    btn.textContent = sample.length > 32 ? `${sample.slice(0, 32)}…` : sample;
    btn.title = sample;
    btn.addEventListener('click', () => {
      el.transcriptInput.value = sample;
      runJudgment(sample);
    });
    el.sampleList.appendChild(btn);
  });
}

function renderJudgment(result) {
  if (!result) {
    el.judgmentContainer.innerHTML =
      '<div class="empty-state">마이크 버튼을 눌러 말하거나 아래 샘플 발화를 클릭하면<br>내용을 분석하고 실행 가능한 액션을 제안합니다.</div>';
    return;
  }

  const urgencyClass = `badge-urgency-${result.urgency || 'normal'}`;
  const confidencePct = Math.round((result.confidence || 0.85) * 100);

  const actionsHtml =
    result.actions && result.actions.length > 0
      ? result.actions
          .map((action, idx) => {
            const done = state.completedActionIds.has(action.id);
            return `
              <div class="action-item" data-action-index="${idx}">
                <div class="action-info">
                  <span class="action-plugin-name">${escapeHtml(action.plugin)}</span>
                  <span class="action-title">${escapeHtml(action.title)}</span>
                  <span class="action-detail">${escapeHtml(action.detail || '')}</span>
                </div>
                ${
                  done
                    ? '<span class="action-status-done">실행됨</span>'
                    : `<button type="button" class="btn btn-primary action-run-btn" data-action-id="${escapeHtml(action.id)}">실행</button>`
                }
              </div>
            `;
          })
          .join('')
      : '<div class="action-detail">연동 실행할 외부 액션이 없는 일반 발화입니다.</div>';

  el.judgmentContainer.innerHTML = `
    <div class="judgment-card">
      <div class="judgment-meta">
        <div class="badge-group">
          <span class="badge badge-intent">${escapeHtml(result.intentLabel)}</span>
          <span class="badge ${urgencyClass}">긴급도: ${escapeHtml(result.urgencyLabel)}</span>
        </div>
        <span class="confidence-text">CONFIDENCE ${confidencePct}% · ${escapeHtml(result.engine)}</span>
      </div>

      <div class="confidence-bar" aria-hidden="true">
        <div class="confidence-bar-fill" style="width: ${confidencePct}%"></div>
      </div>

      <p class="judgment-summary">${escapeHtml(result.summary)}</p>
      <p class="judgment-reasoning">${escapeHtml(result.reasoning)}</p>

      <div class="assistant-reply">
        <p>${escapeHtml(result.reply_text)}</p>
        <button type="button" id="replay-tts-btn" class="btn btn-ghost">다시 듣기</button>
      </div>

      <div class="actions-list">
        ${actionsHtml}
      </div>

      <details class="json-details">
        <summary>구조화 판단 JSON 보기</summary>
        <pre class="json-pre">${escapeHtml(JSON.stringify(result, null, 2))}</pre>
      </details>
    </div>
  `;

  const replayBtn = document.getElementById('replay-tts-btn');
  if (replayBtn) {
    replayBtn.addEventListener('click', () => {
      speakKorean(result.reply_text);
    });
  }

  el.judgmentContainer.querySelectorAll('.action-run-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const actionId = btn.dataset.actionId;
      const action = result.actions.find((a) => a.id === actionId);
      if (!action) return;
      const outcome = await executePluginAction(action, {
        useLocalBackend: state.localBackend,
      });
      if (outcome.ok) {
        state.completedActionIds.add(action.id);
        renderJudgment(result);
        showToast(outcome.message);
      }
    });
  });
}

function renderHistory() {
  if (state.history.length === 0) {
    el.historyList.innerHTML =
      '<div class="empty-state">아직 기록된 음성 판단 내역이 없습니다.</div>';
    return;
  }

  el.historyList.innerHTML = '';
  state.history.forEach((item) => {
    const row = document.createElement('div');
    row.className = 'history-row';
    const timeStr = new Date(item.timestamp).toLocaleTimeString('ko-KR', {
      hour: '2-digit',
      minute: '2-digit',
    });

    row.innerHTML = `
      <div class="history-main">
        <p class="history-transcript">${escapeHtml(item.transcript)}</p>
        <p class="history-sub">${escapeHtml(item.summary)} · ${timeStr}</p>
      </div>
      <span class="badge badge-intent">${escapeHtml(item.intentLabel)}</span>
    `;

    row.addEventListener('click', () => {
      state.currentJudgment = item;
      el.transcriptInput.value = item.transcript;
      renderJudgment(item);
    });

    el.historyList.appendChild(row);
  });
}

async function detectLocalBackend() {
  try {
    const resp = await fetch('/api/health', { cache: 'no-store' });
    if (!resp.ok) return;
    const data = await resp.json();
    if (data && data.ok) {
      state.localBackend = true;
      state.ollamaAvailable = Boolean(data.ollamaAvailable);
      updateEngineBadge();

      const histResp = await fetch('/api/history', { cache: 'no-store' });
      if (histResp.ok) {
        const histData = await histResp.json();
        if (Array.isArray(histData.items)) {
          state.history = histData.items;
          renderHistory();
          renderJudgment(state.history[0] || null);
        }
      }
    }
  } catch {
    state.localBackend = false;
  }
}

async function runJudgment(text) {
  const cleaned = (text || '').trim();
  if (!cleaned) {
    showToast('판단할 발화 내용을 입력하거나 말씀해 주세요.');
    return;
  }

  el.analyzeBtn.disabled = true;
  el.analyzeBtn.textContent = 'ANALYZING…';
  if (el.jarvisOrb) el.jarvisOrb.classList.add('is-analyzing');

  try {
    let result;
    if (state.localBackend) {
      const resp = await fetch('/api/judge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          transcript: cleaned,
          engine: state.engineMode,
          ollamaModel: state.ollamaModel,
          geminiApiKey: state.geminiApiKey,
        }),
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        throw new Error(errBody.error || `로컬 백엔드 오류 (${resp.status})`);
      }
      result = await resp.json();
    } else {
      result = await judgeUtterance(cleaned, {
        geminiApiKey: state.engineMode === 'gemini' ? state.geminiApiKey : '',
      });
    }

    state.currentJudgment = result;
    state.history = [result, ...state.history].slice(0, 30);
    if (!state.localBackend) {
      saveLocalHistory();
    }
    renderJudgment(result);
    renderHistory();

    if (state.ttsEnabled) {
      speakKorean(result.reply_text);
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    el.analyzeBtn.disabled = false;
    el.analyzeBtn.textContent = '내용 판단 실행';
    if (el.jarvisOrb) el.jarvisOrb.classList.remove('is-analyzing');
  }
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function startHudClock() {
  if (!el.hudClock) return;
  const tick = () => {
    const now = new Date();
    el.hudClock.textContent = now.toTimeString().slice(0, 8);
  };
  tick();
  setInterval(tick, 1000);
}

async function init() {
  startHudClock();
  updateEngineBadge();
  updateTtsButton();
  renderSamples();
  renderJudgment(state.history[0] || null);
  renderHistory();

  await detectLocalBackend();

  if (!isSpeechRecognitionSupported()) {
    el.micHint.textContent =
      '현재 브라우저는 실시간 마이크 STT를 지원하지 않습니다. 텍스트 입력 또는 샘플 발화를 사용해 주세요.';
  }

  const voice = new VoiceController({
    canvas: el.waveform,
    onInterim: (text) => {
      el.transcriptInput.value = text;
    },
    onFinal: (text) => {
      el.transcriptInput.value = text;
      runJudgment(text);
    },
    onStateChange: (listening) => {
      el.micBtn.classList.toggle('is-listening', listening);
      if (el.jarvisOrb) el.jarvisOrb.classList.toggle('is-listening', listening);
      el.micBtn.setAttribute('aria-pressed', String(listening));
      el.micStatus.textContent = listening
        ? 'LISTENING… 말씀이 끝나면 자동으로 판단합니다'
        : '코어를 클릭해 음성 명령을 시작하세요';
    },
    onError: (msg) => {
      showToast(msg);
    },
  });

  el.micBtn.addEventListener('click', () => voice.toggle());

  el.analyzeBtn.addEventListener('click', () => {
    runJudgment(el.transcriptInput.value);
  });

  el.transcriptInput.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      runJudgment(el.transcriptInput.value);
    }
  });

  el.ttsToggleBtn.addEventListener('click', () => {
    state.ttsEnabled = !state.ttsEnabled;
    localStorage.setItem(STORAGE_KEYS.TTS_ENABLED, String(state.ttsEnabled));
    updateTtsButton();
    showToast(state.ttsEnabled ? '음성 답변을 켰습니다.' : '음성 답변을 껐습니다.');
  });

  el.clearHistoryBtn.addEventListener('click', async () => {
    if (state.localBackend) {
      await fetch('/api/history', { method: 'DELETE' }).catch(() => {});
    }
    state.history = [];
    state.currentJudgment = null;
    saveLocalHistory();
    renderHistory();
    renderJudgment(null);
    showToast('기록을 모두 비웠습니다.');
  });

  el.settingsBtn.addEventListener('click', () => {
    el.engineModeSelect.value = state.engineMode;
    el.ollamaModelInput.value = state.ollamaModel;
    el.geminiKeyInput.value = state.geminiApiKey;
    el.settingsModal.hidden = false;
  });

  el.closeModalBtn.addEventListener('click', () => {
    el.settingsModal.hidden = true;
  });

  el.settingsModal.addEventListener('click', (e) => {
    if (e.target === el.settingsModal) {
      el.settingsModal.hidden = true;
    }
  });

  el.saveSettingsBtn.addEventListener('click', () => {
    state.engineMode = el.engineModeSelect.value;
    state.ollamaModel = el.ollamaModelInput.value.trim() || 'gemma3';
    state.geminiApiKey = el.geminiKeyInput.value.trim();

    localStorage.setItem(STORAGE_KEYS.ENGINE_MODE, state.engineMode);
    localStorage.setItem(STORAGE_KEYS.OLLAMA_MODEL, state.ollamaModel);
    if (state.geminiApiKey) {
      localStorage.setItem(STORAGE_KEYS.GEMINI_KEY, state.geminiApiKey);
    } else {
      localStorage.removeItem(STORAGE_KEYS.GEMINI_KEY);
    }
    updateEngineBadge();
    el.settingsModal.hidden = true;
    showToast('판단 엔진 설정을 저장했습니다.');
  });
}

init();
