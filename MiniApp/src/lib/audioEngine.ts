/**
 * Streaming HTML5 <audio> engine for Telegram Mini App.
 *
 * Uses a single reusable HTMLAudioElement so iOS/Android background audio focus
 * stays unlocked across track changes, streams progressively via HTTP 206 Range
 * (zero full-file PCM RAM decoding), and pre-warms the next track by trackId
 * using an AbortController-cancellable Range request.
 */
class StreamingAudioEngine {
  private audio: HTMLAudioElement;
  private loadId = 0;
  private currentTrackId: string | null = null;
  private currentUrl = '';
  private prewarmCtrl: AbortController | null = null;
  private warmedIds = new Set<string>();
  private lastPosSync = 0;

  onTimeUpdate: ((currentTime: number, duration: number) => void) | null = null;
  onPlayStateChange: ((playing: boolean) => void) | null = null;
  onBufferingChange: ((buffering: boolean) => void) | null = null;
  onEnded: (() => void) | null = null;
  onError: ((trackId: string, url: string) => void) | null = null;

  constructor() {
    this.audio = document.createElement('audio');
    this.audio.preload = 'auto';
    this.audio.setAttribute('playsinline', '');
    this.audio.setAttribute('webkit-playsinline', '');

    const savedVol = parseFloat(localStorage.getItem('zgrnk_volume') ?? '1');
    this.audio.volume = Number.isFinite(savedVol) ? Math.max(0, Math.min(1, savedVol)) : 1;

    this.audio.addEventListener('timeupdate', () => {
      const dur = this.duration;
      const t = this.currentTime;
      this.onTimeUpdate?.(t, dur);
      const now = Date.now();
      if (now - this.lastPosSync >= 1000) {
        this.lastPosSync = now;
        this.syncMediaSessionPosition();
      }
    });

    const emitDuration = () => {
      const dur = this.duration;
      if (dur > 0) {
        this.onTimeUpdate?.(this.currentTime, dur);
        this.syncMediaSessionPosition();
      }
    };
    this.audio.addEventListener('loadedmetadata', emitDuration);
    this.audio.addEventListener('durationchange', emitDuration);

    this.audio.addEventListener('waiting', () => {
      if (this.currentUrl && !this.audio.paused) {
        this.onBufferingChange?.(true);
      }
    });

    this.audio.addEventListener('playing', () => {
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(true);
      this.syncMediaSessionPosition();
    });

    this.audio.addEventListener('canplay', () => {
      this.onBufferingChange?.(false);
    });

    this.audio.addEventListener('pause', () => {
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(false);
      this.syncMediaSessionPosition();
    });

    this.audio.addEventListener('ended', () => {
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(false);
      this.onEnded?.();
    });

    this.audio.addEventListener('error', () => {
      if (!this.currentUrl || !this.currentTrackId) return;
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(false);
      this.onError?.(this.currentTrackId, this.currentUrl);
    });
  }

  get isPlaying(): boolean {
    return !this.audio.paused && !this.audio.ended && Boolean(this.currentUrl);
  }

  get hasSource(): boolean {
    return Boolean(this.currentUrl);
  }

  get trackId(): string | null {
    return this.currentTrackId;
  }

  get currentTime(): number {
    return Number.isFinite(this.audio.currentTime) ? this.audio.currentTime : 0;
  }

  get duration(): number {
    const d = this.audio.duration;
    return Number.isFinite(d) && d > 0 ? d : 0;
  }

  async playTrack(trackId: string, url: string): Promise<boolean> {
    const reqId = ++this.loadId;
    this.cancelPrewarm();
    this.currentTrackId = trackId;
    this.currentUrl = url;
    this.onBufferingChange?.(true);

    this.audio.pause();
    this.audio.src = url;
    this.audio.load();

    try {
      await this.audio.play();
      if (this.loadId !== reqId) return false;
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(true);
      this.syncMediaSessionPosition();
      return true;
    } catch (err) {
      if (this.loadId !== reqId) return false;
      const name = err instanceof DOMException ? err.name : '';
      if (name === 'AbortError') return false;
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(false);
      throw err;
    }
  }

  pause(): void {
    // Bump loadId so any pending playTrack promise stops cleanly instead of resuming after pause.
    this.loadId++;
    this.audio.pause();
    this.onBufferingChange?.(false);
    this.onPlayStateChange?.(false);
  }

  async resume(): Promise<boolean> {
    if (!this.currentUrl) return false;
    const reqId = ++this.loadId;
    try {
      await this.audio.play();
      if (this.loadId !== reqId) return false;
      this.onPlayStateChange?.(true);
      this.syncMediaSessionPosition();
      return true;
    } catch {
      return false;
    }
  }

  seek(seconds: number): void {
    const dur = this.duration;
    if (dur <= 0) return;
    const clamped = Math.max(0, Math.min(dur, seconds));
    try {
      this.audio.currentTime = clamped;
      this.onTimeUpdate?.(clamped, dur);
      this.syncMediaSessionPosition();
    } catch {
      // ignore if media not seekable yet
    }
  }

  setVolume(v: number): void {
    const clamped = Math.max(0, Math.min(1, v));
    this.audio.volume = clamped;
    try {
      localStorage.setItem('zgrnk_volume', String(clamped));
    } catch {
      // ignore storage quota errors
    }
  }

  stop(): void {
    this.loadId++;
    this.cancelPrewarm();
    this.currentTrackId = null;
    this.currentUrl = '';
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    this.onBufferingChange?.(false);
    this.onPlayStateChange?.(false);
    this.onTimeUpdate?.(0, 0);
  }

  /** Pre-warm backend MinIO/Local Bot API cache for the next track, keyed strictly by trackId. */
  prewarm(trackId: string, url: string): void {
    if (!trackId || !url || this.warmedIds.has(trackId)) return;
    this.cancelPrewarm();
    const ctrl = new AbortController();
    this.prewarmCtrl = ctrl;
    fetch(url, {
      headers: { Range: 'bytes=0-65535' },
      credentials: 'same-origin',
      signal: ctrl.signal,
    })
      .then((res) => {
        if (res.ok || res.status === 206) {
          if (this.warmedIds.size >= 40) {
            const first = this.warmedIds.values().next().value;
            if (first) this.warmedIds.delete(first);
          }
          this.warmedIds.add(trackId);
        }
      })
      .catch(() => {
        // aborted or offline — non-fatal
      });
  }

  cancelPrewarm(): void {
    if (this.prewarmCtrl) {
      this.prewarmCtrl.abort();
      this.prewarmCtrl = null;
    }
  }

  syncMediaSessionPosition(): void {
    if (!('mediaSession' in navigator) || typeof navigator.mediaSession.setPositionState !== 'function') {
      return;
    }
    const dur = this.duration;
    if (!Number.isFinite(dur) || dur <= 0) return;
    const pos = Math.max(0, Math.min(dur, this.currentTime));
    try {
      navigator.mediaSession.setPositionState({
        duration: dur,
        playbackRate: this.audio.playbackRate || 1,
        position: pos,
      });
    } catch {
      // some browsers throw on transient NaN/out-of-range states
    }
  }
}

export const audioEngine = new StreamingAudioEngine();
