/**
 * Voice input (Web Speech API STT), live waveform visualizer (Web Audio API),
 * and Korean voice reply (SpeechSynthesis TTS).
 */

export function isSpeechRecognitionSupported() {
  return Boolean(window.SpeechRecognition || window.webkitSpeechRecognition);
}

export class VoiceController {
  constructor({ canvas, onInterim, onFinal, onStateChange, onError }) {
    this.canvas = canvas;
    this.ctx = canvas ? canvas.getContext('2d') : null;
    this.onInterim = onInterim || (() => {});
    this.onFinal = onFinal || (() => {});
    this.onStateChange = onStateChange || (() => {});
    this.onError = onError || (() => {});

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

    this.recognition.onstart = () => {
      this.isListening = true;
      this.onStateChange(true);
      this._startAudioVisualizer();
    };

    this.recognition.onresult = (event) => {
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
    };

    try {
      this.recognition.start();
    } catch (err) {
      this.onError(`음성 인식을 시작할 수 없습니다: ${err.message}`);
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
    ctx.clearRect(0, 0, width, height);
    ctx.strokeStyle = '#cfc9bc';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(0, height / 2);
    ctx.lineTo(width, height / 2);
    ctx.stroke();
  }

  _drawActiveWave() {
    if (!this.canvas || !this.ctx) return;
    const { width, height } = this.canvas;
    const ctx = this.ctx;
    ctx.clearRect(0, 0, width, height);

    const bars = 36;
    const gap = width / bars;
    ctx.fillStyle = '#c94a2b';

    if (this.analyser) {
      const data = new Uint8Array(this.analyser.frequencyBinCount);
      this.analyser.getByteFrequencyData(data);
      for (let i = 0; i < bars; i++) {
        const value = data[i % data.length] / 255;
        const barHeight = Math.max(4, value * (height - 8));
        const x = i * gap + gap * 0.25;
        const y = (height - barHeight) / 2;
        ctx.fillRect(x, y, gap * 0.5, barHeight);
      }
    } else {
      this.phase += 0.14;
      for (let i = 0; i < bars; i++) {
        const wave = Math.abs(Math.sin(this.phase + i * 0.35));
        const barHeight = 6 + wave * (height - 16);
        const x = i * gap + gap * 0.25;
        const y = (height - barHeight) / 2;
        ctx.fillRect(x, y, gap * 0.5, barHeight);
      }
    }
  }
}

export function speakKorean(text) {
  if (!('speechSynthesis' in window) || !text) return false;
  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = 'ko-KR';
  utterance.rate = 1.03;
  utterance.pitch = 1.0;

  const voices = window.speechSynthesis.getVoices();
  const koVoice = voices.find((v) => v.lang.toLowerCase().startsWith('ko'));
  if (koVoice) {
    utterance.voice = koVoice;
  }

  window.speechSynthesis.speak(utterance);
  return true;
}
