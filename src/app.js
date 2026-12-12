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
  judging: false,
  speaking: false,
  wakeProcessing: false,
  // Continuous call: every utterance is a command until "대화 끝". Never saved, so a
  // reload always closes the microphone.
  callMode: false,
  // Wake word (Phase 2) — settings live in the local backend (SQLite), so the
  // feature is only available when the page is served by local_app.py.
  wake: {
    available: false,
    enabled: false,
    wakeWords: ['자비스', '헤이 자비스'],
    sensitivity: 0.75,
    prefixOnly: true,
    // Phase 3: requested engine + whether the optional openWakeWord package is installed.
    engine: 'transcript',
    activeEngine: 'transcript',
    openWakeWordAvailable: false,
  },
};

const WAKE_ENGINE_LABELS = {
  transcript: '음성 인식(STT) 전사 방식',
  openwakeword: 'openWakeWord 오프라인',
};

const wakeIdleBadge = () => `호출어 대기 중 — "${state.wake.wakeWords[0] || '자비스'}"라고 불러 주세요`;
const CALL_BADGE = '통화 중 — 호출어 없이 말씀하세요. "대화 끝"이라고 하면 종료합니다';
const idleBadge = () => (state.callMode ? CALL_BADGE : wakeIdleBadge());
const WAKE_PROMPT_BADGE = '호출 감지 — 명령을 말씀하세요';
const WAKE_COMMAND_WINDOW_MS = 4500;
const WAKE_RELISTEN_DELAY_MS = 400;

let voice = null;
let listenSource = 'manual'; // 'manual' (mic click) | 'wake' (standby loop)
let pendingManualListen = false;
let wakeLoopBlocked = false;
let wakeRelistenTimer = null;
let wakePromptTimer = null;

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
  wakeToggleBtn: document.getElementById('wake-toggle-btn'),
  callToggleBtn: document.getElementById('call-toggle-btn'),
  wakeBadge: document.getElementById('wake-badge'),
  wakeSettings: document.getElementById('wake-settings'),
  wakeEnabledInput: document.getElementById('wake-enabled-input'),
  wakeWordsInput: document.getElementById('wake-words-input'),
  wakeSensitivityInput: document.getElementById('wake-sensitivity-input'),
  wakeSensitivityValue: document.getElementById('wake-sensitivity-value'),
  wakeSettingsHelp: document.getElementById('wake-settings-help'),
  wakeEngineSelect: document.getElementById('wake-engine-select'),
  wakeEngineStatus: document.getElementById('wake-engine-status'),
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
    el.engineLabel.textContent = `${prefix}Gemini 3.5 Flash (무료 API)`;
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
      speakReply(result.reply_text);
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
        if (action.type === 'query_history' && state.ttsEnabled) speakReply(outcome.message);
        if (action.type === 'timer_set') startTimerPolling();
      } else {
        showToast(outcome.message || '작업을 실행하지 못했습니다.');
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

// ---------------------------------------------------------------------------
// Wake word (Phase 2)
// ---------------------------------------------------------------------------

async function postJson(url, body) {
  const resp = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  return { ok: resp.ok, status: resp.status, data };
}

function applyWakeConfig(data) {
  state.wake.enabled = Boolean(data.enabled);
  if (Array.isArray(data.wakeWords)) state.wake.wakeWords = data.wakeWords;
  if (typeof data.sensitivity === 'number') state.wake.sensitivity = data.sensitivity;
  if (typeof data.prefixOnly === 'boolean') state.wake.prefixOnly = data.prefixOnly;
  if (typeof data.engine === 'string') state.wake.engine = data.engine;
  if (typeof data.activeEngine === 'string') state.wake.activeEngine = data.activeEngine;
  if (typeof data.openWakeWordAvailable === 'boolean') {
    state.wake.openWakeWordAvailable = data.openWakeWordAvailable;
  }
}

function wakeEngineStatusText() {
  const { engine, activeEngine, openWakeWordAvailable } = state.wake;
  const installed = openWakeWordAvailable
    ? 'openWakeWord 설치됨.'
    : 'openWakeWord 미설치 (pip install openwakeword onnxruntime).';
  const active = `이 PC에서 이 설정이 실제로 쓰는 엔진: ${WAKE_ENGINE_LABELS[activeEngine] || activeEngine}.`;
  const fallback =
    engine !== 'transcript' && activeEngine === 'transcript'
      ? ' 미설치라서 전사 방식으로 자동 전환됩니다.'
      : '';
  return `${installed} ${active}${fallback} 브라우저 화면은 항상 전사 방식으로 호출어를 듣습니다.`;
}

// Timers run in the local Python backend; the page polls for completions while any
// timer is active so it can show a toast and read the result aloud.
const TIMER_POLL_MS = 1000;
let timerPollHandle = null;
let timerSeenUntil = Date.now() / 1000;

async function pollTimers() {
  try {
    const resp = await fetch(`/api/timers?since=${timerSeenUntil}`, { cache: 'no-store' });
    if (!resp.ok) return;
    const data = await resp.json();
    for (const fired of data.fired || []) {
      timerSeenUntil = Math.max(timerSeenUntil, fired.firedAt);
      showToast(fired.message);
      if (state.ttsEnabled) speakReply(fired.message);
    }
    if (!(data.active || []).length && timerPollHandle) {
      clearInterval(timerPollHandle);
      timerPollHandle = null;
    }
  } catch {
    // Backend unavailable: keep polling quietly until the next tick.
  }
}

function startTimerPolling() {
  if (!state.localBackend || timerPollHandle) return;
  timerPollHandle = setInterval(pollTimers, TIMER_POLL_MS);
}

async function loadWakeConfig() {
  if (!state.localBackend) return;
  try {
    const resp = await fetch('/api/wake-word/config', { cache: 'no-store' });
    if (!resp.ok) return;
    applyWakeConfig(await resp.json());
    state.wake.available = true;
  } catch {
    state.wake.available = false;
  }
}

/** Save (partial) wake settings to the backend. Returns true on success. */
async function saveWakeConfig(partial) {
  try {
    const { ok, data } = await postJson('/api/wake-word/config', partial);
    if (!ok) {
      showToast(data.error || '호출어 설정을 저장하지 못했습니다.');
      return false;
    }
    applyWakeConfig(data);
    updateWakeUi();
    return true;
  } catch (err) {
    showToast(`호출어 설정 저장 오류: ${err.message}`);
    return false;
  }
}

function setWakeBadge(text, isPrompt = false) {
  if (!el.wakeBadge) return;
  el.wakeBadge.hidden = !text;
  el.wakeBadge.textContent = text || '';
  el.wakeBadge.classList.toggle('is-prompt', Boolean(isPrompt));
}

function updateWakeUi() {
  if (el.wakeToggleBtn) {
    el.wakeToggleBtn.hidden = !state.wake.available;
    el.wakeToggleBtn.textContent = state.wake.enabled ? '호출어 대기: 켜짐' : '호출어 대기: 꺼짐';
    el.wakeToggleBtn.setAttribute('aria-pressed', String(state.wake.enabled));
  }
  if (el.callToggleBtn) {
    el.callToggleBtn.hidden = !state.wake.available || !isSpeechRecognitionSupported();
    el.callToggleBtn.textContent = state.callMode ? '연속 통화: 켜짐' : '연속 통화: 꺼짐';
    el.callToggleBtn.setAttribute('aria-pressed', String(state.callMode));
  }
  if (el.wakeSettings) {
    el.wakeSettings.disabled = !state.wake.available;
  }
  if (el.wakeSettingsHelp && !state.wake.available) {
    el.wakeSettingsHelp.textContent = '호출어 대기는 로컬 앱(local_app.py / .exe)으로 실행했을 때만 사용할 수 있습니다.';
  }
  if (el.wakeEngineStatus) {
    el.wakeEngineStatus.textContent = state.wake.available ? wakeEngineStatusText() : '';
  }
  setWakeBadge(state.wake.available && (state.wake.enabled || state.callMode) ? idleBadge() : '');
}

function fillWakeSettingsForm() {
  if (!el.wakeEnabledInput) return;
  el.wakeEnabledInput.checked = state.wake.enabled;
  el.wakeWordsInput.value = state.wake.wakeWords.join(', ');
  el.wakeSensitivityInput.value = String(state.wake.sensitivity);
  el.wakeSensitivityValue.textContent = Number(state.wake.sensitivity).toFixed(2);
  if (el.wakeEngineSelect) el.wakeEngineSelect.value = state.wake.engine;
}

function readWakeSettingsForm() {
  return {
    enabled: el.wakeEnabledInput.checked,
    wakeWords: el.wakeWordsInput.value
      .split(',')
      .map((w) => w.trim())
      .filter(Boolean),
    sensitivity: Number(el.wakeSensitivityInput.value),
    ...(el.wakeEngineSelect ? { engine: el.wakeEngineSelect.value } : {}),
  };
}

function setCallMode(on) {
  state.callMode = on;
  wakeLoopBlocked = false;
  clearTimeout(wakePromptTimer);
  updateWakeUi();
  if (on) scheduleWakeListen(0);
  else if (!state.wake.enabled) stopWakeLoop();
}

function wakeLoopActive() {
  return state.wake.available && (state.wake.enabled || state.callMode) && !wakeLoopBlocked && Boolean(voice);
}

function scheduleWakeListen(delayMs = WAKE_RELISTEN_DELAY_MS) {
  clearTimeout(wakeRelistenTimer);
  if (!wakeLoopActive()) return;
  wakeRelistenTimer = setTimeout(() => {
    if (!wakeLoopActive() || voice.isListening || state.judging || state.speaking || state.wakeProcessing) return;
    listenSource = 'wake';
    voice.start();
  }, delayMs);
}

function stopWakeLoop() {
  clearTimeout(wakeRelistenTimer);
  if (voice && voice.isListening && listenSource === 'wake') {
    voice.stop();
  }
}

function notifyTts(event) {
  if (!state.wake.available) return;
  postJson('/api/wake-word/tts', { event }).catch(() => {});
}

/** Speak a reply; while speaking, the wake word loop is paused and echo is guarded. */
let speechToken = 0;

function speakReply(text) {
  if (!text) return false;
  const token = ++speechToken;
  // Guard before playback starts so the mic never hears the first syllables.
  state.speaking = true;
  stopWakeLoop();
  const started = speakKorean(text, {
    onEnd: () => {
      // speakKorean() cancels any previous utterance, whose onend/onerror fires late:
      // only the latest utterance may release the guard.
      if (token !== speechToken) return;
      state.speaking = false;
      notifyTts('end');
      scheduleWakeListen();
    },
  });
  if (started) {
    notifyTts('start');
  } else {
    state.speaking = false;
    scheduleWakeListen();
  }
  return started;
}

async function handleWakeTranscript(text) {
  const speechStartedMsAgo = voice && voice.speechStartedAt ? Date.now() - voice.speechStartedAt : 0;
  state.wakeProcessing = true;
  let res;
  try {
    res = await postJson('/api/wake-word/process', {
      transcript: text,
      speechStartedMsAgo,
      callMode: state.callMode,
    });
  } catch (err) {
    showToast(`호출어 처리 오류: ${err.message}`);
    state.wakeProcessing = false;
    scheduleWakeListen();
    return;
  } finally {
    state.wakeProcessing = false;
  }
  if (!res.ok) {
    showToast(res.data.error || '호출어 처리에 실패했습니다.');
    scheduleWakeListen();
    return;
  }

  const { action, command } = res.data;
  if (action === 'execute_command' && command) {
    clearTimeout(wakePromptTimer);
    setWakeBadge('');
    el.transcriptInput.value = command;
    await runJudgment(command); // re-arms the loop itself (after TTS if any)
    if (wakeLoopActive()) setWakeBadge(idleBadge());
    return;
  }
  if (action === 'call_ended') {
    setCallMode(false);
    showToast('연속 통화를 종료했습니다.');
    scheduleWakeListen(); // back to wake word standby, if that is on
    return;
  }
  if (action === 'prompt_command') {
    setWakeBadge(WAKE_PROMPT_BADGE, true);
    clearTimeout(wakePromptTimer);
    wakePromptTimer = setTimeout(() => {
      if (wakeLoopActive()) setWakeBadge(idleBadge());
    }, WAKE_COMMAND_WINDOW_MS);
  }
  // 'prompt_command' / 'ignored' -> listen again for the wake word or the command.
  scheduleWakeListen(0);
}

async function runJudgment(text) {
  const cleaned = (text || '').trim();
  if (!cleaned) {
    showToast('판단할 발화 내용을 입력하거나 말씀해 주세요.');
    return;
  }

  state.judging = true;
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
      speakReply(result.reply_text);
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    state.judging = false;
    el.analyzeBtn.disabled = false;
    el.analyzeBtn.textContent = '내용 판단 실행';
    if (el.jarvisOrb) el.jarvisOrb.classList.remove('is-analyzing');
    if (!state.speaking) scheduleWakeListen();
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
  await loadWakeConfig();
  updateWakeUi();

  if (!isSpeechRecognitionSupported()) {
    el.micHint.textContent =
      '현재 브라우저는 실시간 마이크 STT를 지원하지 않습니다. 텍스트 입력 또는 샘플 발화를 사용해 주세요.';
  }

  voice = new VoiceController({
    canvas: el.waveform,
    onInterim: (text) => {
      el.transcriptInput.value = text;
    },
    onFinal: (text) => {
      el.transcriptInput.value = text;
      // An explicit mic click runs whatever was said. Background listening goes through the
      // state machine, and is dropped if standby / the call was switched off mid-sentence.
      if (listenSource === 'wake') {
        if (wakeLoopActive()) handleWakeTranscript(text);
      } else {
        runJudgment(text);
      }
    },
    onStateChange: (listening) => {
      const standby = listenSource === 'wake';
      el.micBtn.classList.toggle('is-listening', listening && !standby);
      if (el.jarvisOrb) el.jarvisOrb.classList.toggle('is-listening', listening && !standby);
      el.micBtn.setAttribute('aria-pressed', String(listening && !standby));
      if (listening && standby) {
        el.micStatus.textContent = state.callMode
          ? 'CALL… 듣고 있습니다'
          : 'STANDBY… 호출어를 기다리고 있습니다';
      } else {
        el.micStatus.textContent = listening
          ? 'LISTENING… 말씀이 끝나면 자동으로 판단합니다'
          : '코어를 클릭해 음성 명령을 시작하세요';
      }
    },
    onError: (msg) => {
      // Standby loop errors (e.g. network hiccups) shouldn't spam toasts every few seconds.
      if (listenSource !== 'wake') showToast(msg);
    },
    onSessionEnd: ({ error }) => {
      if (error === 'not-allowed' || error === 'service-not-allowed' || error === 'start-failed') {
        if (wakeLoopActive()) {
          if (state.callMode) setCallMode(false);
          wakeLoopBlocked = true;
          showToast('마이크를 사용할 수 없어 듣기를 멈췄습니다. 마이크 권한을 확인해 주세요.');
        }
        return;
      }
      if (pendingManualListen) {
        pendingManualListen = false;
        listenSource = 'manual';
        voice.start();
        return;
      }
      // Browsers stop recognition after silence; re-arm the standby loop.
      if (!state.judging && !state.speaking) scheduleWakeListen();
    },
  });

  el.micBtn.addEventListener('click', () => {
    if (voice.isListening && listenSource === 'wake') {
      // Mic click during standby -> switch to an explicit manual capture.
      clearTimeout(wakeRelistenTimer);
      pendingManualListen = true;
      voice.stop();
      return;
    }
    clearTimeout(wakeRelistenTimer);
    listenSource = 'manual';
    wakeLoopBlocked = false;
    voice.toggle();
  });

  if (el.wakeToggleBtn) {
    el.wakeToggleBtn.addEventListener('click', async () => {
      const next = !state.wake.enabled;
      if (!(await saveWakeConfig({ enabled: next }))) return;
      wakeLoopBlocked = false;
      if (next) {
        showToast('호출어 대기를 켰습니다. "자비스"라고 불러 보세요.');
        scheduleWakeListen(0);
      } else {
        if (!state.callMode) stopWakeLoop();
        showToast('호출어 대기를 껐습니다.');
      }
    });
  }

  if (el.callToggleBtn) {
    el.callToggleBtn.addEventListener('click', () => {
      setCallMode(!state.callMode);
      showToast(state.callMode ? '연속 통화를 시작했습니다.' : '연속 통화를 종료했습니다.');
    });
  }

  if (el.wakeSensitivityInput) {
    el.wakeSensitivityInput.addEventListener('input', () => {
      el.wakeSensitivityValue.textContent = Number(el.wakeSensitivityInput.value).toFixed(2);
    });
  }

  if (wakeLoopActive()) scheduleWakeListen(600);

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
    fillWakeSettingsForm();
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

  el.saveSettingsBtn.addEventListener('click', async () => {
    if (state.wake.available) {
      const wasEnabled = state.wake.enabled;
      // Invalid wake words (e.g. 1 letter) keep the modal open and the old settings intact.
      if (!(await saveWakeConfig(readWakeSettingsForm()))) return;
      wakeLoopBlocked = false;
      if (state.wake.enabled && !wasEnabled) scheduleWakeListen(0);
      if (!state.wake.enabled && wasEnabled && !state.callMode) stopWakeLoop();
    }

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
    showToast(state.wake.available ? '판단 엔진·호출어 설정을 저장했습니다.' : '판단 엔진 설정을 저장했습니다.');
  });
}

init();
