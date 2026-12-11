/**
 * Voice input (Web Speech API STT), live waveform visualizer (Web Audio API),
 * and Korean voice reply (SpeechSynthesis TTS).
 */

export function isSpeechRecognitionSupported() {
  return Boolean(window.SpeechRecognition || window.webkitSpeechRecognition);
}

export class VoiceController {
  constructor({ canvas, onInterim, onFinal, onStateChange, onError, onSessionEnd }) {
    this.canvas = canvas;
    this.ctx = canvas ? canvas.getContext('2d') : null;
    this.onInterim = onInterim || (() => {});
    this.onFinal = onFinal || (() => {});
    this.onStateChange = onStateChange || (() => {});
    this.onError = onError || (() => {});
    // Called once per recognition session after it fully ends (used by the wake word
    // standby loop to re-arm listening). Receives { hadFinal, error }.
    this.onSessionEnd = onSessionEnd || (() => {});
    this.lastError = '';
    this.speechStartedAt = 0;

    this.isListening = false;
    this.recognition = null;
    this.audioContext = null;
    this.analyser = null;
    this.mediaStream = null;
    this.rafId = null;
    this.phase = 0;

    this._drawIdleWave();
  }

  async start() {
    if (this.isListening) return;

    const SpeechRecognition =
      window.SpeechRecognition || window.webkitSpeechRecognition;

    if (!SpeechRecognition) {
      this.onError(
        '이 브라우저는 Web Speech API를 지원하지 않습니다. Chrome/Edge를 사용하거나 아래 텍스트/샘플 발화를 이용하세요.'
      );
      return;
    }

    this.recognition = new SpeechRecognition();
    this.recognition.lang = 'ko-KR';
    this.recognition.interimResults = true;
    this.recognition.continuous = false;
    this.recognition.maxAlternatives = 1;

    let finalTranscript = '';
    this.lastError = '';
    this.speechStartedAt = 0;

    // Remember when the user actually started talking (wake word command window).
    this.recognition.onspeechstart = () => {
      if (!this.speechStartedAt) this.speechStartedAt = Date.now();
    };

    this.recognition.onstart = () => {
      this.isListening = true;
      this.onStateChange(true);
      this._startAudioVisualizer();
    };

    this.recognition.onresult = (event) => {
      if (!this.speechStartedAt) this.speechStartedAt = Date.now();
      let interim = '';
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const chunk = event.results[i][0].transcript;
        if (event.results[i].isFinal) {
          finalTranscript += chunk;
        } else {
          interim += chunk;
        }
      }
      this.onInterim((finalTranscript + interim).trim());
    };

    this.recognition.onerror = (event) => {
      this.lastError = event.error || '';
      if (event.error === 'not-allowed') {
        this.onError('마이크 권한이 거부되었습니다. 브라우저 설정에서 마이크를 허용해 주세요.');
      } else if (event.error !== 'no-speech' && event.error !== 'aborted') {
        this.onError(`음성 인식 오류: ${event.error}`);
      }
    };

    this.recognition.onend = () => {
      this.isListening = false;
      this.onStateChange(false);
      this._stopAudioVisualizer();
      const cleaned = finalTranscript.trim();
      if (cleaned) {
        this.onFinal(cleaned);
      }
      this.onSessionEnd({ hadFinal: Boolean(cleaned), error: this.lastError });
    };

    try {
      this.recognition.start();
    } catch (err) {
      this.onError(`음성 인식을 시작할 수 없습니다: ${err.message}`);
      this.onSessionEnd({ hadFinal: false, error: 'start-failed' });
    }
  }

  stop() {
    if (this.recognition && this.isListening) {
      this.recognition.stop();
    }
    this.isListening = false;
    this.onStateChange(false);
    this._stopAudioVisualizer();
  }

  toggle() {
    if (this.isListening) {
      this.stop();
    } else {
      this.start();
    }
  }

  async _startAudioVisualizer() {
    if (!this.canvas || !this.ctx) return;

    try {
      if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
        this.mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        this.audioContext = new (window.AudioContext || window.webkitAudioContext)();
        const source = this.audioContext.createMediaStreamSource(this.mediaStream);
        this.analyser = this.audioContext.createAnalyser();
        this.analyser.fftSize = 128;
        source.connect(this.analyser);
      }
    } catch {
      // Fallback to animated synthetic listening wave if mic stream isn't separately available.
      this.analyser = null;
    }

    const render = () => {
      if (!this.isListening) return;
      this._drawActiveWave();
      this.rafId = requestAnimationFrame(render);
    };
    render();
  }

  _stopAudioVisualizer() {
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    if (this.mediaStream) {
      this.mediaStream.getTracks().forEach((t) => t.stop());
      this.mediaStream = null;
    }
    if (this.audioContext) {
      this.audioContext.close().catch(() => {});
      this.audioContext = null;
    }
    this.analyser = null;
    this._drawIdleWave();
  }

  _drawIdleWave() {
    if (!this.canvas || !this.ctx) return;
    const { width, height } = this.canvas;
    const ctx = this.ctx;
    const cx = width / 2;
    const cy = height / 2;
    const baseRadius = Math.min(cx, cy) - 24;

    ctx.clearRect(0, 0, width, height);
    const ticks = 48;
    for (let i = 0; i < ticks; i++) {
      const angle = (i / ticks) * Math.PI * 2;
      const len = i % 4 === 0 ? 7 : 3.5;
      const x1 = cx + Math.cos(angle) * baseRadius;
      const y1 = cy + Math.sin(angle) * baseRadius;
      const x2 = cx + Math.cos(angle) * (baseRadius + len);
      const y2 = cy + Math.sin(angle) * (baseRadius + len);

      ctx.strokeStyle = i % 4 === 0 ? 'rgba(0, 229, 255, 0.55)' : 'rgba(0, 229, 255, 0.22)';
      ctx.lineWidth = i % 4 === 0 ? 1.8 : 1;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
    }
  }

  _drawActiveWave() {
    if (!this.canvas || !this.ctx) return;
    const { width, height } = this.canvas;
    const ctx = this.ctx;
    const cx = width / 2;
    const cy = height / 2;
    const baseRadius = Math.min(cx, cy) - 26;

    ctx.clearRect(0, 0, width, height);
    const bars = 48;

    let freqData = null;
    if (this.analyser) {
      freqData = new Uint8Array(this.analyser.frequencyBinCount);
      this.analyser.getByteFrequencyData(freqData);
    } else {
      this.phase += 0.16;
    }

    for (let i = 0; i < bars; i++) {
      const angle = (i / bars) * Math.PI * 2;
      const value = freqData
        ? freqData[i % freqData.length] / 255
        : 0.25 + 0.75 * Math.abs(Math.sin(this.phase + i * 0.42));
      const spike = 5 + value * 20;

      const x1 = cx + Math.cos(angle) * baseRadius;
      const y1 = cy + Math.sin(angle) * baseRadius;
      const x2 = cx + Math.cos(angle) * (baseRadius + spike);
      const y2 = cy + Math.sin(angle) * (baseRadius + spike);

      ctx.strokeStyle = value > 0.6 ? 'rgba(255, 59, 92, 0.9)' : 'rgba(0, 229, 255, 0.85)';
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
    }
  }
}

/**
 * Speak Korean text. Optional `onStart` / `onEnd` hooks let the wake word echo
 * guard know when the assistant's own voice is playing (`onEnd` also fires on error).
 */
export function speakKorean(text, { onStart, onEnd } = {}) {
  if (!('speechSynthesis' in window) || !text) return false;
  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = 'ko-KR';
  utterance.rate = 1.03;
  utterance.pitch = 1.0;
  if (onStart) utterance.onstart = () => onStart();
  if (onEnd) {
    utterance.onend = () => onEnd();
    utterance.onerror = () => onEnd();
  }

  const voices = window.speechSynthesis.getVoices();
  const koVoice = voices.find((v) => v.lang.toLowerCase().startsWith('ko'));
  if (koVoice) {
    utterance.voice = koVoice;
  }

  window.speechSynthesis.speak(utterance);
  return true;
}
