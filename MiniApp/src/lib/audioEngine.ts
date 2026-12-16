const PREFETCH_DELAY_MS = 2500;
const MAX_PREFETCH_BYTES = 20 * 1024 * 1024; // 20 MiB cap for in-memory Blob prefetch
const MAX_PREFETCH_CACHE = 3; // LRU cap (~20-40 MiB peak RAM)

/**
 * Streaming HTML5 <audio> engine for Telegram Mini App & standalone PWA.
 *
 * Uses a single reusable HTMLAudioElement so Android/iOS background audio focus
 * stays unlocked across track changes, avoids releasing focus between consecutive
 * tracks on lockscreen (`fromEnded`), retries transient background play failures,
 * and prefetches the next track into an LRU Blob cache for zero-latency switching.
 */
class StreamingAudioEngine {
  private audio: HTMLAudioElement;
  private loadId = 0;
  private currentTrackId: string | null = null;
  private currentUrl = '';
  private prewarmTimer: ReturnType<typeof setTimeout> | null = null;
  private prewarmCtrl: AbortController | null = null;
  private prefetchedBlobs = new Map<string, string>();
  private activeBlobUrl: string | null = null;
  private pendingRevoke: string[] = [];
  private warmedIds = new Set<string>();
  private lastPosSync = 0;
  private transitioning = false;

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
      this.transitioning = false;
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(true);
      this.syncMediaSessionPosition();
    });

    this.audio.addEventListener('canplay', () => {
      this.onBufferingChange?.(false);
    });

    this.audio.addEventListener('pause', () => {
      if (this.transitioning) return;
      this.onBufferingChange?.(false);
      this.onPlayStateChange?.(false);
      this.syncMediaSessionPosition();
    });

    this.audio.addEventListener('ended', () => {
      // Keep UI/MediaSession alive across immediate next-track transition on lockscreen
      this.transitioning = true;
      this.onEnded?.();
    });

    this.audio.addEventListener('error', () => {
      if (!this.currentUrl || !this.currentTrackId) return;
      if (this.transitioning) return;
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

  async playTrack(
    trackId: string,
    url: string,
    opts: { fromEnded?: boolean } = {},
  ): Promise<boolean> {
    const reqId = ++this.loadId;
    this.cancelPrewarm();
    this.currentTrackId = trackId;
    this.currentUrl = url;
    this.transitioning = true;

    let cachedBlobUrl = this.prefetchedBlobs.get(trackId) ?? null;
    if (cachedBlobUrl) {
      // Refresh LRU recency
      this.prefetchedBlobs.delete(trackId);
      this.prefetchedBlobs.set(trackId, cachedBlobUrl);
    } else {
      this.onBufferingChange?.(true);
    }

    // Avoid calling pause() during automatic ended->next transition so Android
    // never releases audio focus between tracks while the screen is locked.
    if (!opts.fromEnded) {
      this.audio.pause();
    }

    const maxAttempts = opts.fromEnded ? 3 : cachedBlobUrl ? 2 : 1;
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      if (this.loadId !== reqId) return false;
      const usingBlob = Boolean(cachedBlobUrl);
      const src = cachedBlobUrl ?? url;
      this.activeBlobUrl = usingBlob ? src : null;
      this.audio.src = src;
      this.audio.load();
      this.flushPendingRevokes();
      try {
        await this.audio.play();
        if (this.loadId !== reqId) return false;
        this.transitioning = false;
        this.onBufferingChange?.(false);
        this.onPlayStateChange?.(true);
        this.syncMediaSessionPosition();
        return true;
      } catch (err) {
        if (this.loadId !== reqId) return false;
        const name = err instanceof DOMException ? err.name : '';
        if (name === 'AbortError') {
          this.transitioning = false;
          return false;
        }
        if (usingBlob && name !== 'NotAllowedError') {
          // Discard failed blob and immediately fall back to live network URL
          this.evictPrefetch(trackId);
          cachedBlobUrl = null;
          this.onBufferingChange?.(true);
          if (attempt < maxAttempts) continue;
        }
        if (name !== 'NotAllowedError' && attempt < maxAttempts) {
          await new Promise((r) => setTimeout(r, 600 * attempt));
          continue;
        }
        this.transitioning = false;
        this.onBufferingChange?.(false);
        this.onPlayStateChange?.(false);
        this.onError?.(trackId, url);
        throw err;
      }
    }
    this.transitioning = false;
    return false;
  }

  pause(): void {
    this.loadId++;
    this.transitioning = false;
    this.audio.pause();
    this.onBufferingChange?.(false);
    this.onPlayStateChange?.(false);
  }

  async resume(): Promise<boolean> {
    if (!this.currentUrl) return false;
    const reqId = ++this.loadId;
    this.transitioning = false;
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
    this.transitioning = false;
    this.cancelPrewarm();
    this.currentTrackId = null;
    this.currentUrl = '';
    this.activeBlobUrl = null;
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    this.flushPendingRevokes();
    this.onBufferingChange?.(false);
    this.onPlayStateChange?.(false);
    this.onTimeUpdate?.(0, 0);
  }

  private revokeOrDefer(blobUrl: string): void {
    if (blobUrl === this.activeBlobUrl) {
      if (!this.pendingRevoke.includes(blobUrl)) {
        this.pendingRevoke.push(blobUrl);
      }
      return;
    }
    try {
      URL.revokeObjectURL(blobUrl);
    } catch {
      // ignore invalid object URL
    }
  }

  private flushPendingRevokes(): void {
    if (this.pendingRevoke.length === 0) return;
    const stillActive: string[] = [];
    for (const u of this.pendingRevoke) {
      if (u === this.activeBlobUrl) {
        stillActive.push(u);
      } else {
        try {
          URL.revokeObjectURL(u);
        } catch {
          // ignore
        }
      }
    }
    this.pendingRevoke = stillActive;
  }

  private storePrefetchedBlob(trackId: string, blob: Blob): void {
    const existing = this.prefetchedBlobs.get(trackId);
    if (existing) {
      this.prefetchedBlobs.delete(trackId);
      this.revokeOrDefer(existing);
    }
    const blobUrl = URL.createObjectURL(blob);
    this.prefetchedBlobs.set(trackId, blobUrl);

    while (this.prefetchedBlobs.size > MAX_PREFETCH_CACHE) {
      let victimKey: string | null = null;
      for (const k of this.prefetchedBlobs.keys()) {
        if (k !== this.currentTrackId && k !== trackId) {
          victimKey = k;
          break;
        }
      }
      if (!victimKey) break;
      const victimUrl = this.prefetchedBlobs.get(victimKey);
      this.prefetchedBlobs.delete(victimKey);
      if (victimUrl) this.revokeOrDefer(victimUrl);
    }
  }

  evictPrefetch(trackId: string): void {
    this.warmedIds.delete(trackId);
    const existing = this.prefetchedBlobs.get(trackId);
    if (existing) {
      this.prefetchedBlobs.delete(trackId);
      this.revokeOrDefer(existing);
    }
  }

  /**
   * Prefetch the next track into an LRU Blob cache after a short delay so it never
   * competes with the current track's initial buffering. Oversized tracks (>20 MiB)
   * still warm the backend MinIO cache via headers, then abort body download.
   */
  prewarm(trackId: string, url: string): void {
    if (!trackId || !url) return;
    if (this.prefetchedBlobs.has(trackId) || this.warmedIds.has(trackId)) return;
    this.cancelPrewarm();
    this.prewarmTimer = setTimeout(() => {
      this.prewarmTimer = null;
      if (this.prefetchedBlobs.has(trackId) || this.warmedIds.has(trackId)) return;
      const ctrl = new AbortController();
      this.prewarmCtrl = ctrl;
      fetch(url, {
        credentials: 'same-origin',
        signal: ctrl.signal,
      })
        .then(async (res) => {
          if (!res.ok) return;
          const cl = Number(res.headers.get('Content-Length') || '0');
          if (cl > MAX_PREFETCH_BYTES) {
            // Backend cache/MinIO upload is already triggered; skip RAM buffering
            res.body?.cancel().catch(() => {});
            this.rememberWarmed(trackId);
            return;
          }
          const blob = await res.blob();
          if (ctrl.signal.aborted || blob.size === 0) return;
          if (blob.size > MAX_PREFETCH_BYTES) {
            this.rememberWarmed(trackId);
            return;
          }
          this.storePrefetchedBlob(trackId, blob);
        })
        .catch(() => {
          // aborted or offline — non-fatal
        })
        .finally(() => {
          if (this.prewarmCtrl === ctrl) {
            this.prewarmCtrl = null;
          }
        });
    }, PREFETCH_DELAY_MS);
  }

  private rememberWarmed(trackId: string): void {
    if (this.warmedIds.size >= 40) {
      const first = this.warmedIds.values().next().value;
      if (first) this.warmedIds.delete(first);
    }
    this.warmedIds.add(trackId);
  }

  cancelPrewarm(): void {
    if (this.prewarmTimer !== null) {
      clearTimeout(this.prewarmTimer);
      this.prewarmTimer = null;
    }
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
