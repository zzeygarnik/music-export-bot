import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AnimatePresence } from 'motion/react';
import { Virtuoso } from 'react-virtuoso';
import { Download, Heart, ListPlus, Search, Smartphone, X } from 'lucide-react';
import type { BeforeInstallPromptEvent, Playlist, RepeatMode, TabId, Track } from './types';
import {
  AuthRequiredError,
  addTrackToPlaylistApi,
  buildStreamUrl,
  createMagicLinkApi,
  createPlaylistApi,
  deletePlaylistApi,
  deleteTrackApi,
  fetchCoverDataUrl,
  fetchPlaylists,
  fetchTracks,
  getInitData,
  probeStreamStatus,
  refreshPlayerSession,
  removeTrackFromPlaylistApi,
  renamePlaylistApi,
  setFavoriteApi,
  startImportApi,
} from './lib/api';
import { audioEngine } from './lib/audioEngine';
import { hapticImpact, hapticNotify } from './lib/utils';
import { BottomNav } from './components/BottomNav';
import { FullPlayer } from './components/FullPlayer';
import { PlayerBar } from './components/PlayerBar';
import { PlaylistSheet } from './components/PlaylistSheet';
import { PlaylistsView } from './components/PlaylistsView';
import { TrackItem } from './components/TrackItem';

const SKIP_DELETE_CONFIRM_KEY = 'zgrnk_skip_delete_confirm';

interface ConfirmState {
  message: string;
  confirmLabel: string;
  onConfirm: () => void;
  secondaryLabel?: string;
  onSecondaryConfirm?: () => void;
}

function isStandaloneMode(): boolean {
  return (
    window.matchMedia?.('(display-mode: standalone)')?.matches === true ||
    (window.navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

function isIosSafari(): boolean {
  const ua = navigator.userAgent;
  return /iP(hone|ad|od)/.test(ua) && /WebKit/.test(ua) && !/CriOS|FxiOS/.test(ua);
}

export default function App() {
  const [tracks, setTracks] = useState<Track[]>([]);
  const [playlists, setPlaylists] = useState<Playlist[]>([]);
  const [loading, setLoading] = useState(true);
  const [authRequired, setAuthRequired] = useState(false);
  const [activeTab, setActiveTab] = useState<TabId>('library');
  const [selectedPlaylistId, setSelectedPlaylistId] = useState<number | null>(null);
  const [searchQuery, setSearchQuery] = useState('');

  // PWA install & Telegram detection
  const isTelegram = Boolean(getInitData());
  const [standalone, setStandalone] = useState(() => isStandaloneMode());
  const [installPrompt, setInstallPrompt] = useState<BeforeInstallPromptEvent | null>(null);
  const [openingPwa, setOpeningPwa] = useState(false);

  // Playback state keyed strictly by track.id
  const [playingTrackId, setPlayingTrackId] = useState<string | null>(null);
  const [queueIds, setQueueIds] = useState<string[]>([]);
  const [isPlaying, setIsPlaying] = useState(false);
  const [buffering, setBuffering] = useState(false);
  const [isPlayerOpen, setIsPlayerOpen] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [totalDuration, setTotalDuration] = useState(0);
  const [isShuffle, setIsShuffle] = useState(false);
  const [repeatMode, setRepeatMode] = useState<RepeatMode>(0);
  const [volume, setVolume] = useState(() => {
    const v = parseFloat(localStorage.getItem('zgrnk_volume') ?? '1');
    return Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 1;
  });

  // Modals & toast
  const [playlistSheetTrack, setPlaylistSheetTrack] = useState<Track | null>(null);
  const [confirmState, setConfirmState] = useState<ConfirmState | null>(null);
  const [toastMsg, setToastMsg] = useState<string | null>(null);
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const showToast = useCallback((msg: string) => {
    setToastMsg(msg);
    clearTimeout(toastTimerRef.current);
    toastTimerRef.current = setTimeout(() => setToastMsg(null), 2800);
  }, []);

  const askConfirm = useCallback(
    (
      message: string,
      confirmLabel: string,
      onConfirm: () => void,
      secondary?: { label: string; onConfirm: () => void },
    ) => {
      setConfirmState({
        message,
        confirmLabel,
        onConfirm,
        secondaryLabel: secondary?.label,
        onSecondaryConfirm: secondary?.onConfirm,
      });
    },
    [],
  );

  const tracksById = useMemo(() => {
    const map = new Map<string, Track>();
    for (const t of tracks) map.set(t.id, t);
    return map;
  }, [tracks]);

  const tracksRef = useRef<Track[]>([]);
  const tracksByIdRef = useRef<Map<string, Track>>(new Map());
  const queueIdsRef = useRef<string[]>([]);
  const playingTrackIdRef = useRef<string | null>(null);
  const repeatModeRef = useRef<RepeatMode>(0);
  const isShuffleRef = useRef(false);
  const userWantsPlayRef = useRef(false);
  const prevVolumeRef = useRef(1);
  const shuffleHistoryRef = useRef<string[]>([]);
  const nextShuffleIdRef = useRef<string | null>(null);
  const retriedAuthIdsRef = useRef<Set<string>>(new Set());
  const handleNextRef = useRef<(fromEnded?: boolean) => void>(() => {});
  const handlePrevRef = useRef<() => void>(() => {});
  const playTrackByIdRef = useRef<
    (trackId: string, queue?: string[], fromEnded?: boolean) => Promise<void>
  >(async () => {});

  useEffect(() => {
    tracksRef.current = tracks;
    tracksByIdRef.current = tracksById;
  }, [tracks, tracksById]);
  useEffect(() => {
    queueIdsRef.current = queueIds;
  }, [queueIds]);
  useEffect(() => {
    playingTrackIdRef.current = playingTrackId;
  }, [playingTrackId]);
  useEffect(() => {
    repeatModeRef.current = repeatMode;
  }, [repeatMode]);
  useEffect(() => {
    isShuffleRef.current = isShuffle;
  }, [isShuffle]);

  const currentTrack = useMemo(() => {
    if (playingTrackId && tracksById.has(playingTrackId)) {
      return tracksById.get(playingTrackId)!;
    }
    return tracks[0] ?? null;
  }, [playingTrackId, tracksById, tracks]);

  const favoriteTracks = useMemo(() => tracks.filter((t) => t.isFavorite), [tracks]);

  const filteredTracks = useMemo(() => {
    const base = activeTab === 'favorites' ? favoriteTracks : tracks;
    const q = searchQuery.trim().toLowerCase();
    if (!q) return base;
    return base.filter(
      (track) =>
        track.title.toLowerCase().includes(q) || track.artist.toLowerCase().includes(q),
    );
  }, [activeTab, favoriteTracks, tracks, searchQuery]);

  // ------------------------------------------------------------------
  // Capture Chrome PWA install prompt (Android WebAPK / Desktop PWA)
  // ------------------------------------------------------------------
  useEffect(() => {
    const onPrompt = (e: Event) => {
      e.preventDefault();
      setInstallPrompt(e as BeforeInstallPromptEvent);
    };
    const onInstalled = () => {
      setInstallPrompt(null);
      setStandalone(true);
      showToast('ZGRNK Music установлено на экран!');
    };
    window.addEventListener('beforeinstallprompt', onPrompt);
    window.addEventListener('appinstalled', onInstalled);
    return () => {
      window.removeEventListener('beforeinstallprompt', onPrompt);
      window.removeEventListener('appinstalled', onInstalled);
    };
  }, [showToast]);

  // ------------------------------------------------------------------
  // Media Session metadata (upgrades artwork to data: URL for WallPaperPlus / Android)
  // ------------------------------------------------------------------
  const updateMediaSession = useCallback((track: Track) => {
    if (!('mediaSession' in navigator)) return;
    const absCover = track.coverUrl
      ? new URL(track.coverUrl, window.location.origin).href
      : '';
    const fallbackIcon = new URL('/player/icons/icon-512.png', window.location.origin).href;

    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      album: 'ZGRNK Music',
      artwork: [
        { src: absCover || fallbackIcon, sizes: '512x512', type: absCover ? 'image/jpeg' : 'image/png' },
      ],
    });

    if (track.coverUrl) {
      const targetId = track.id;
      fetchCoverDataUrl(track.coverUrl).then((dataUrl) => {
        if (!dataUrl || !('mediaSession' in navigator)) return;
        const activeId = playingTrackIdRef.current ?? tracksRef.current[0]?.id;
        if (activeId !== targetId) return;
        const fresh = tracksByIdRef.current.get(targetId) ?? track;
        navigator.mediaSession.metadata = new MediaMetadata({
          title: fresh.title,
          artist: fresh.artist,
          album: 'ZGRNK Music',
          artwork: [{ src: dataUrl, sizes: '512x512', type: 'image/jpeg' }],
        });
      });
    }
  }, []);

  // ------------------------------------------------------------------
  // Pre-select & pre-warm next track (both sequential AND Shuffle!)
  // ------------------------------------------------------------------
  const pickNextShuffleId = useCallback((currentId: string, queue: string[]): string | null => {
    const candidates = queue.filter((id) => id !== currentId && tracksByIdRef.current.has(id));
    if (candidates.length === 0) return null;
    return candidates[Math.floor(Math.random() * candidates.length)];
  }, []);

  const prewarmNext = useCallback(
    (trackId: string, queue: string[]) => {
      if (queue.length < 2) {
        nextShuffleIdRef.current = null;
        return;
      }
      if (isShuffleRef.current) {
        const nextId = pickNextShuffleId(trackId, queue);
        nextShuffleIdRef.current = nextId;
        if (nextId) audioEngine.prewarm(nextId, buildStreamUrl(nextId));
        return;
      }
      nextShuffleIdRef.current = null;
      const idx = queue.indexOf(trackId);
      if (idx < 0) return;
      const nextId = queue[(idx + 1) % queue.length];
      if (nextId && nextId !== trackId) {
        audioEngine.prewarm(nextId, buildStreamUrl(nextId));
      }
    },
    [pickNextShuffleId],
  );

  // ------------------------------------------------------------------
  // Core playback
  // ------------------------------------------------------------------
  const playTrackById = useCallback(
    async (trackId: string, explicitQueue?: string[], fromEnded = false) => {
      const track = tracksByIdRef.current.get(trackId);
      if (!track) return;

      const activeQueue =
        explicitQueue && explicitQueue.length > 0
          ? explicitQueue
          : queueIdsRef.current.length > 0 && queueIdsRef.current.includes(trackId)
            ? queueIdsRef.current
            : tracksRef.current.map((t) => t.id);

      setQueueIds(activeQueue);
      queueIdsRef.current = activeQueue;
      setPlayingTrackId(track.id);
      playingTrackIdRef.current = track.id;
      setCurrentTime(0);
      setTotalDuration(track.durationSec || 0);
      userWantsPlayRef.current = true;
      updateMediaSession(track);

      try {
        const started = await audioEngine.playTrack(track.id, buildStreamUrl(track.id), {
          fromEnded,
        });
        if (started) {
          retriedAuthIdsRef.current.delete(track.id);
          prewarmNext(track.id, activeQueue);
        }
      } catch {
        // Error handler on audioEngine probes HEAD status (401/404/410)
      }
    },
    [prewarmNext, updateMediaSession],
  );

  useEffect(() => {
    playTrackByIdRef.current = playTrackById;
  }, [playTrackById]);

  const handlePlayFromList = useCallback(
    (track: Track, visibleList: Track[]) => {
      hapticImpact('light');
      if (track.id === playingTrackIdRef.current && (audioEngine.isPlaying || buffering)) {
        audioEngine.pause();
        userWantsPlayRef.current = false;
        return;
      }
      if (track.id === playingTrackIdRef.current && audioEngine.hasSource) {
        userWantsPlayRef.current = true;
        audioEngine.resume().catch(() => {});
        return;
      }
      if (playingTrackIdRef.current && playingTrackIdRef.current !== track.id) {
        shuffleHistoryRef.current = [...shuffleHistoryRef.current.slice(-49), playingTrackIdRef.current];
      }
      playTrackById(track.id, visibleList.map((t) => t.id));
    },
    [buffering, playTrackById],
  );

  const togglePlay = useCallback(async () => {
    if (!currentTrack) return;
    hapticImpact('light');
    if (audioEngine.isPlaying || buffering) {
      audioEngine.pause();
      userWantsPlayRef.current = false;
      return;
    }
    if (audioEngine.hasSource && audioEngine.trackId === currentTrack.id) {
      userWantsPlayRef.current = true;
      const ok = await audioEngine.resume();
      if (!ok) {
        await playTrackById(currentTrack.id);
      }
    } else {
      await playTrackById(currentTrack.id);
    }
  }, [buffering, currentTrack, playTrackById]);

  const getEffectiveQueue = useCallback((): string[] => {
    const valid = queueIdsRef.current.filter((id) => tracksByIdRef.current.has(id));
    if (valid.length > 0) return valid;
    return tracksRef.current.map((t) => t.id);
  }, []);

  const handleNext = useCallback(
    (fromEnded = false) => {
      const queue = getEffectiveQueue();
      if (queue.length === 0) return;
      if (!fromEnded) hapticImpact('light');
      const curId = playingTrackIdRef.current;
      if (curId) {
        shuffleHistoryRef.current = [...shuffleHistoryRef.current.slice(-49), curId];
      }
      if (isShuffleRef.current && queue.length > 1) {
        const preselected = nextShuffleIdRef.current;
        const nextId =
          preselected && preselected !== curId && queue.includes(preselected) && tracksByIdRef.current.has(preselected)
            ? preselected
            : pickNextShuffleId(curId ?? '', queue);
        nextShuffleIdRef.current = null;
        if (nextId) {
          playTrackById(nextId, queue, fromEnded);
          return;
        }
      }
      const idx = curId ? queue.indexOf(curId) : -1;
      const nextId = queue[(idx + 1) % queue.length];
      playTrackById(nextId, queue, fromEnded);
    },
    [getEffectiveQueue, pickNextShuffleId, playTrackById],
  );

  const handlePrev = useCallback(() => {
    const queue = getEffectiveQueue();
    if (queue.length === 0) return;
    hapticImpact('light');
    if (audioEngine.currentTime > 3) {
      audioEngine.seek(0);
      return;
    }
    if (isShuffleRef.current && shuffleHistoryRef.current.length > 0) {
      const history = [...shuffleHistoryRef.current];
      while (history.length > 0) {
        const prevId = history.pop()!;
        if (tracksByIdRef.current.has(prevId)) {
          shuffleHistoryRef.current = history;
          playTrackById(prevId, queue);
          return;
        }
      }
      shuffleHistoryRef.current = [];
    }
    const curId = playingTrackIdRef.current;
    const idx = curId ? queue.indexOf(curId) : 0;
    const prevIdx = idx > 0 ? idx - 1 : queue.length - 1;
    playTrackById(queue[prevIdx], queue);
  }, [getEffectiveQueue, playTrackById]);

  useEffect(() => {
    handleNextRef.current = handleNext;
  }, [handleNext]);
  useEffect(() => {
    handlePrevRef.current = handlePrev;
  }, [handlePrev]);

  const handleSeek = useCallback(
    (progress: number) => {
      const dur = audioEngine.duration || totalDuration;
      if (dur <= 0) return;
      const t = Math.max(0, Math.min(1, progress)) * dur;
      audioEngine.seek(t);
      setCurrentTime(t);
    },
    [totalDuration],
  );

  const handleVolumeChange = useCallback((v: number) => {
    if (v > 0) prevVolumeRef.current = v;
    setVolume(v);
    audioEngine.setVolume(v);
  }, []);

  const handleToggleMute = useCallback(() => {
    if (volume > 0) {
      prevVolumeRef.current = volume;
      setVolume(0);
      audioEngine.setVolume(0);
    } else {
      const restore = prevVolumeRef.current > 0 ? prevVolumeRef.current : 1;
      setVolume(restore);
      audioEngine.setVolume(restore);
    }
  }, [volume]);

  const handleToggleShuffle = useCallback(() => {
    hapticImpact('light');
    setIsShuffle((prev) => {
      const next = !prev;
      isShuffleRef.current = next;
      const curId = playingTrackIdRef.current;
      if (curId) prewarmNext(curId, getEffectiveQueue());
      return next;
    });
  }, [getEffectiveQueue, prewarmNext]);

  const handleToggleRepeat = useCallback(() => {
    hapticImpact('light');
    setRepeatMode((cur) => {
      if (cur === 0) return 1;
      if (cur === 1) return 2;
      if (cur === 2) return 3;
      if (cur === 3) return 'inf';
      return 0;
    });
  }, []);

  // ------------------------------------------------------------------
  // Wire streaming audio engine callbacks once
  // ------------------------------------------------------------------
  useEffect(() => {
    audioEngine.onTimeUpdate = (t, d) => {
      setCurrentTime(t);
      if (d > 0) setTotalDuration(d);
    };
    audioEngine.onPlayStateChange = (playing) => {
      setIsPlaying(playing);
    };
    audioEngine.onBufferingChange = (buf) => {
      setBuffering(buf);
    };
    audioEngine.onEnded = () => {
      const rm = repeatModeRef.current;
      if (rm === 'inf') {
        audioEngine.seek(0);
        audioEngine.resume().catch(() => {});
      } else if (rm > 0) {
        setRepeatMode(((rm as number) - 1) as RepeatMode);
        audioEngine.seek(0);
        audioEngine.resume().catch(() => {});
      } else {
        handleNextRef.current(true);
      }
    };
    audioEngine.onError = async (trackId, url) => {
      if (playingTrackIdRef.current !== trackId) return;
      const status = await probeStreamStatus(url);
      if (status === 401 && !retriedAuthIdsRef.current.has(trackId)) {
        retriedAuthIdsRef.current.add(trackId);
        if (getInitData()) {
          const ok = await refreshPlayerSession();
          if (ok && playingTrackIdRef.current === trackId) {
            playTrackByIdRef.current(trackId).catch(() => {});
            return;
          }
        } else {
          setAuthRequired(true);
          return;
        }
      }
      if (status === 404 || status === 410) {
        audioEngine.evictPrefetch(trackId);
        setTracks((prev) => prev.filter((t) => t.id !== trackId));
        setQueueIds((prev) => prev.filter((id) => id !== trackId));
        showToast('Трек недоступен и убран из списка');
        setTimeout(() => handleNextRef.current(true), 150);
        return;
      }
      userWantsPlayRef.current = false;
      showToast('Не удалось воспроизвести трек');
    };
    return () => {
      audioEngine.stop();
    };
  }, [showToast]);

  // ------------------------------------------------------------------
  // Media Session action handlers & state sync
  // ------------------------------------------------------------------
  useEffect(() => {
    if (!('mediaSession' in navigator)) return;
    const ms = navigator.mediaSession;
    ms.setActionHandler('play', () => {
      userWantsPlayRef.current = true;
      if (audioEngine.hasSource) {
        audioEngine.resume().catch(() => {});
      } else {
        const targetId = playingTrackIdRef.current ?? tracksRef.current[0]?.id;
        if (targetId) playTrackByIdRef.current(targetId).catch(() => {});
      }
    });
    ms.setActionHandler('pause', () => {
      userWantsPlayRef.current = false;
      audioEngine.pause();
    });
    ms.setActionHandler('nexttrack', () => handleNextRef.current(false));
    ms.setActionHandler('previoustrack', () => handlePrevRef.current());
    ms.setActionHandler('seekto', (e) => {
      if (e.seekTime != null) {
        audioEngine.seek(e.seekTime);
        setCurrentTime(e.seekTime);
      }
    });
    ms.setActionHandler('seekforward', (e) => {
      const dur = audioEngine.duration;
      if (dur > 0) audioEngine.seek(Math.min(dur, audioEngine.currentTime + (e.seekOffset ?? 10)));
    });
    ms.setActionHandler('seekbackward', (e) => {
      audioEngine.seek(Math.max(0, audioEngine.currentTime - (e.seekOffset ?? 10)));
    });
  }, []);

  useEffect(() => {
    if (currentTrack) updateMediaSession(currentTrack);
  }, [currentTrack, updateMediaSession]);

  useEffect(() => {
    if (!('mediaSession' in navigator)) return;
    navigator.mediaSession.playbackState = isPlaying || buffering ? 'playing' : 'paused';
  }, [isPlaying, buffering]);

  // ------------------------------------------------------------------
  // Telegram WebApp BackButton stack
  // ------------------------------------------------------------------
  useEffect(() => {
    const bb = window.Telegram?.WebApp?.BackButton;
    if (!bb || !getInitData()) return;
    const hasLayer = Boolean(
      confirmState || playlistSheetTrack || isPlayerOpen || (activeTab === 'playlists' && selectedPlaylistId != null),
    );
    if (!hasLayer) {
      bb.hide();
      return;
    }
    const onBack = () => {
      if (confirmState) setConfirmState(null);
      else if (playlistSheetTrack) setPlaylistSheetTrack(null);
      else if (isPlayerOpen) setIsPlayerOpen(false);
      else if (activeTab === 'playlists' && selectedPlaylistId != null) setSelectedPlaylistId(null);
    };
    bb.show();
    bb.onClick(onBack);
    return () => {
      bb.offClick(onBack);
    };
  }, [confirmState, playlistSheetTrack, isPlayerOpen, activeTab, selectedPlaylistId]);

  // ------------------------------------------------------------------
  // Initial session bootstrap (works in BOTH Telegram Mini App & PWA!)
  // ------------------------------------------------------------------
  useEffect(() => {
    const syncViewport = () => {
      const h = window.Telegram?.WebApp?.viewportHeight;
      if (h) document.documentElement.style.setProperty('--tg-viewport-height', `${h}px`);
    };

    const loadAll = async (silent = false) => {
      const tg = window.Telegram?.WebApp;
      const initData = getInitData();
      if (tg && initData) {
        tg.ready();
        tg.expand();
        syncViewport();
      }

      if (!silent && tracksRef.current.length === 0) setLoading(true);
      try {
        if (initData) {
          await refreshPlayerSession();
        }
        const [loadedTracks, loadedPlaylists] = await Promise.all([
          fetchTracks(),
          fetchPlaylists().catch(() => [] as Playlist[]),
        ]);
        setAuthRequired(false);
        setTracks(loadedTracks);
        setPlaylists(loadedPlaylists);
        if (playingTrackIdRef.current && !loadedTracks.some((t) => t.id === playingTrackIdRef.current)) {
          setPlayingTrackId(null);
        }
      } catch (err) {
        if (err instanceof AuthRequiredError) {
          setAuthRequired(true);
        } else if (!silent) {
          showToast('Не удалось загрузить библиотеку');
        }
      } finally {
        setLoading(false);
      }
    };

    loadAll(false);

    const tryResume = () => {
      if (userWantsPlayRef.current && !audioEngine.isPlaying && audioEngine.hasSource) {
        audioEngine.resume().catch(() => {});
      }
    };
    const onVisible = () => {
      if (document.visibilityState !== 'visible') return;
      loadAll(true);
      tryResume();
    };

    document.addEventListener('visibilitychange', onVisible);
    window.Telegram?.WebApp?.onEvent?.('activated', onVisible);
    window.Telegram?.WebApp?.onEvent?.('viewportChanged', syncViewport);
    window.addEventListener('focus', tryResume);
    window.addEventListener('pageshow', tryResume);
    return () => {
      document.removeEventListener('visibilitychange', onVisible);
      window.Telegram?.WebApp?.offEvent?.('activated', onVisible);
      window.Telegram?.WebApp?.offEvent?.('viewportChanged', syncViewport);
      window.removeEventListener('focus', tryResume);
      window.removeEventListener('pageshow', tryResume);
    };
  }, [showToast]);

  // ------------------------------------------------------------------
  // PWA actions: Open in Browser (from Telegram) / Install PWA (in Chrome/Safari)
  // ------------------------------------------------------------------
  const handleOpenAsApp = useCallback(async () => {
    if (openingPwa) return;
    hapticImpact('light');
    setOpeningPwa(true);
    try {
      const url = await createMagicLinkApi();
      if (!url) {
        showToast('Не удалось создать ссылку для входа');
        return;
      }
      const tg = window.Telegram?.WebApp;
      if (tg?.openLink) {
        tg.openLink(url, { try_instant_view: false });
      } else {
        window.open(url, '_blank', 'noopener,noreferrer');
      }
    } finally {
      setOpeningPwa(false);
    }
  }, [openingPwa, showToast]);

  const handleInstallPwa = useCallback(async () => {
    if (installPrompt) {
      await installPrompt.prompt();
      const choice = await installPrompt.userChoice;
      if (choice.outcome === 'accepted') {
        setInstallPrompt(null);
      }
      return;
    }
    if (isIosSafari()) {
      showToast('В Safari нажми «Поделиться» → «На экран «Домой»»');
    } else {
      showToast('В меню браузера выбери «Установить приложение»');
    }
  }, [installPrompt, showToast]);

  // ------------------------------------------------------------------
  // Library, Favorites & Playlists mutations
  // ------------------------------------------------------------------
  const executeDeleteTrack = useCallback(
    (fileId: string) => {
      audioEngine.evictPrefetch(fileId);
      if (nextShuffleIdRef.current === fileId) {
        nextShuffleIdRef.current = null;
      }
      if (playingTrackIdRef.current === fileId) {
        audioEngine.stop();
        userWantsPlayRef.current = false;
        setIsPlaying(false);
        setBuffering(false);
        setPlayingTrackId(null);
        setIsPlayerOpen(false);
      }
      setTracks((prev) => prev.filter((t) => t.id !== fileId));
      setQueueIds((prev) => prev.filter((id) => id !== fileId));
      shuffleHistoryRef.current = shuffleHistoryRef.current.filter((id) => id !== fileId);
      setPlaylists((prev) =>
        prev.map((pl) => {
          if (!pl.fileIds.includes(fileId)) return pl;
          const fileIds = pl.fileIds.filter((id) => id !== fileId);
          return { ...pl, fileIds, trackCount: fileIds.length };
        }),
      );
      hapticNotify('warning');
      showToast('Трек удалён из библиотеки');
      deleteTrackApi(fileId)
        .then((ok) => {
          if (!ok) showToast('Не удалось удалить трек на сервере');
        })
        .catch(() => {
          showToast('Не удалось удалить трек на сервере');
        });
    },
    [showToast],
  );

  const requestDeleteTrack = useCallback(
    (track: Track) => {
      let skipConfirm = false;
      try {
        skipConfirm = localStorage.getItem(SKIP_DELETE_CONFIRM_KEY) === '1';
      } catch {
        // ignore storage restrictions
      }
      if (skipConfirm) {
        executeDeleteTrack(track.id);
        return;
      }
      askConfirm(
        `Удалить «${track.title}» из библиотеки?`,
        'Удалить',
        () => executeDeleteTrack(track.id),
        {
          label: 'Да, и больше не спрашивать',
          onConfirm: () => {
            try {
              localStorage.setItem(SKIP_DELETE_CONFIRM_KEY, '1');
            } catch {
              // ignore storage restrictions
            }
            executeDeleteTrack(track.id);
          },
        },
      );
    },
    [askConfirm, executeDeleteTrack],
  );

  const handleToggleFavorite = useCallback(
    async (fileId: string) => {
      const target = tracksByIdRef.current.get(fileId);
      if (!target) return;
      const nextFav = !target.isFavorite;
      hapticImpact('light');
      setTracks((prev) =>
        prev.map((t) => (t.id === fileId ? { ...t, isFavorite: nextFav } : t)),
      );
      const ok = await setFavoriteApi(fileId, nextFav);
      if (!ok) {
        setTracks((prev) =>
          prev.map((t) => (t.id === fileId ? { ...t, isFavorite: !nextFav } : t)),
        );
        showToast('Не удалось обновить избранное');
      } else {
        showToast(nextFav ? 'Добавлено в избранное' : 'Убрано из избранного');
      }
    },
    [showToast],
  );

  const handleUpdateMeta = useCallback(
    (fileId: string, updates: { title?: string; artist?: string; coverUrl?: string }) => {
      setTracks((prev) => prev.map((t) => (t.id === fileId ? { ...t, ...updates } : t)));
    },
    [],
  );

  const handleCreatePlaylist = useCallback(
    async (name: string) => {
      const created = await createPlaylistApi(name);
      if (!created) {
        showToast('Не удалось создать плейлист');
        return;
      }
      setPlaylists((prev) => [created, ...prev]);
      hapticNotify('success');
      showToast(`Плейлист «${created.name}» создан`);
    },
    [showToast],
  );

  const handleCreatePlaylistWithTrack = useCallback(
    async (name: string, fileId: string) => {
      const created = await createPlaylistApi(name);
      if (!created) {
        showToast('Не удалось создать плейлист');
        return;
      }
      const added = await addTrackToPlaylistApi(created.id, fileId);
      const nextPl: Playlist = added
        ? { ...created, fileIds: [fileId], trackCount: 1 }
        : created;
      setPlaylists((prev) => [nextPl, ...prev]);
      hapticNotify('success');
      showToast(`Добавлено в «${created.name}»`);
    },
    [showToast],
  );

  const handleRenamePlaylist = useCallback(
    async (playlistId: number, name: string) => {
      const ok = await renamePlaylistApi(playlistId, name);
      if (!ok) {
        showToast('Не удалось переименовать плейлист');
        return;
      }
      setPlaylists((prev) => prev.map((p) => (p.id === playlistId ? { ...p, name } : p)));
      hapticNotify('success');
    },
    [showToast],
  );

  const handleDeletePlaylist = useCallback(
    (playlist: Playlist) => {
      askConfirm(`Удалить плейлист «${playlist.name}»? Треки останутся в библиотеке.`, 'Удалить', async () => {
        const ok = await deletePlaylistApi(playlist.id);
        if (!ok) {
          showToast('Не удалось удалить плейлист');
          return;
        }
        setPlaylists((prev) => prev.filter((p) => p.id !== playlist.id));
        if (selectedPlaylistId === playlist.id) setSelectedPlaylistId(null);
        hapticNotify('warning');
        showToast('Плейлист удалён');
      });
    },
    [askConfirm, selectedPlaylistId, showToast],
  );

  const handleToggleTrackInPlaylist = useCallback(
    async (playlistId: number, fileId: string, inPlaylist: boolean) => {
      hapticImpact('light');
      const ok = inPlaylist
        ? await removeTrackFromPlaylistApi(playlistId, fileId)
        : await addTrackToPlaylistApi(playlistId, fileId);
      if (!ok) {
        showToast('Не удалось обновить плейлист');
        return;
      }
      setPlaylists((prev) =>
        prev.map((pl) => {
          if (pl.id !== playlistId) return pl;
          const fileIds = inPlaylist
            ? pl.fileIds.filter((id) => id !== fileId)
            : pl.fileIds.includes(fileId)
              ? pl.fileIds
              : [...pl.fileIds, fileId];
          return { ...pl, fileIds, trackCount: fileIds.length };
        }),
      );
    },
    [showToast],
  );

  const handleRemoveTrackFromPlaylist = useCallback(
    async (playlistId: number, fileId: string) => {
      const ok = await removeTrackFromPlaylistApi(playlistId, fileId);
      if (!ok) {
        showToast('Не удалось убрать трек');
        return;
      }
      setPlaylists((prev) =>
        prev.map((pl) => {
          if (pl.id !== playlistId) return pl;
          const fileIds = pl.fileIds.filter((id) => id !== fileId);
          return { ...pl, fileIds, trackCount: fileIds.length };
        }),
      );
      showToast('Трек убран из плейлиста');
    },
    [showToast],
  );

  const handleImportClick = useCallback(async () => {
    const tg = window.Telegram?.WebApp;
    try {
      const res = await startImportApi();
      if (!res.ok) {
        showToast(`Ошибка сервера (${res.status})`);
        return;
      }
      if (getInitData()) {
        tg?.close();
      } else {
        showToast('Открой бота в Telegram — он ждёт твои аудиофайлы');
      }
    } catch {
      showToast('Не удалось запустить импорт');
    }
  }, [showToast]);

  const showInstallBtn = !isTelegram && !standalone && !authRequired && (Boolean(installPrompt) || isIosSafari());

  return (
    <div className="h-full flex flex-col bg-surface overflow-x-hidden">
      <header className="fixed top-0 w-full z-50 flex items-center justify-between px-4 h-16 bg-[#0d0d14]/95 border-b border-white/5">
        <div className="w-10 flex items-center justify-start">
          {isTelegram && (
            <button
              onClick={handleOpenAsApp}
              disabled={openingPwa}
              title="Открыть как отдельное приложение (PWA)"
              className="w-8 h-8 rounded-full bg-primary/15 hover:bg-primary/30 active:scale-95 flex items-center justify-center transition-all disabled:opacity-50"
            >
              <Smartphone className="w-4 h-4 text-primary" />
            </button>
          )}
          {showInstallBtn && (
            <button
              onClick={handleInstallPwa}
              title="Установить на главный экран"
              className="w-8 h-8 rounded-full bg-primary/20 hover:bg-primary/35 active:scale-95 flex items-center justify-center transition-all"
            >
              <Download className="w-4 h-4 text-primary" />
            </button>
          )}
        </div>
        <div className="text-2xl font-black text-on-surface tracking-tight">
          ZGRNK Music
        </div>
        <div className="w-10 flex justify-end">
          {!authRequired && (
            <button
              onClick={handleImportClick}
              title="Добавить треки через бота"
              className="w-8 h-8 rounded-full bg-primary/15 hover:bg-primary/30 active:scale-95 flex items-center justify-center transition-all"
            >
              <ListPlus className="w-4 h-4 text-primary" />
            </button>
          )}
        </div>
      </header>

      <main id="track-scroll" className="flex-1 flex flex-col pt-20 pb-44 overflow-hidden">
        {loading && (
          <p className="text-center text-on-surface-variant text-sm pt-8">Загружаем треки…</p>
        )}

        {!loading && authRequired && (
          <div className="flex-1 flex items-center justify-center px-6">
            <div className="w-full max-w-sm glass rounded-3xl p-6 flex flex-col items-center text-center gap-4">
              <div className="w-14 h-14 rounded-2xl bg-primary/15 flex items-center justify-center">
                <Smartphone className="w-7 h-7 text-primary" />
              </div>
              <h2 className="text-lg font-bold text-on-surface">Привяжи плеер через Telegram</h2>
              <p className="text-sm text-on-surface-variant leading-relaxed">
                Открой плеер в боте <b>@FvckCensxrship_bot</b> и нажми иконку телефона в левом верхнем углу — браузер войдёт автоматически.
              </p>
              <a
                href="https://t.me/FvckCensxrship_bot"
                className="w-full py-3 rounded-xl bg-primary text-on-primary font-semibold text-sm active:scale-95 transition-transform"
              >
                Открыть @FvckCensxrship_bot
              </a>
            </div>
          </div>
        )}

        {!loading && !authRequired && activeTab === 'playlists' && (
          <PlaylistsView
            playlists={playlists}
            tracksById={tracksById}
            selectedPlaylistId={selectedPlaylistId}
            onSelectPlaylist={setSelectedPlaylistId}
            playingTrackId={playingTrackId}
            isPlaying={isPlaying}
            onPlayTrack={handlePlayFromList}
            onCreatePlaylist={handleCreatePlaylist}
            onRenamePlaylist={handleRenamePlaylist}
            onDeletePlaylist={handleDeletePlaylist}
            onRemoveTrackFromPlaylist={handleRemoveTrackFromPlaylist}
            onOpenPlaylistSheet={setPlaylistSheetTrack}
          />
        )}

        {!loading && !authRequired && activeTab !== 'playlists' && (
          <>
            {tracks.length === 0 ? (
              <div className="flex flex-col items-center gap-4 pt-24 text-on-surface-variant">
                <span className="text-5xl opacity-30">🎵</span>
                <p className="text-base font-semibold text-center px-8">
                  Ты ещё не скачал ни одного трека через бота
                </p>
              </div>
            ) : activeTab === 'favorites' && favoriteTracks.length === 0 ? (
              <div className="flex flex-col items-center gap-3 pt-24 text-on-surface-variant text-center px-8">
                <Heart className="w-12 h-12 opacity-30" />
                <p className="text-base font-semibold">В избранном пока пусто</p>
                <p className="text-xs opacity-70">Нажми ❤️ в плеере, чтобы сохранить любимые треки</p>
              </div>
            ) : (
              <>
                {showInstallBtn && (
                  <div className="mx-4 mb-2 max-w-2xl md:mx-auto w-[calc(100%-2rem)] flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl bg-primary/12 border border-primary/25 shrink-0">
                    <span className="text-xs text-on-surface leading-snug">
                      Установи <b>ZGRNK Music</b> на экран — заработает системный плеер и фон
                    </span>
                    <button
                      onClick={handleInstallPwa}
                      className="px-3 py-1.5 rounded-lg bg-primary text-on-primary text-xs font-bold shrink-0 active:scale-95 transition-transform"
                    >
                      Установить
                    </button>
                  </div>
                )}

                <div className="relative mb-2 mx-4 max-w-2xl md:mx-auto flex-shrink-0 w-[calc(100%-2rem)]">
                  <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-on-surface-variant pointer-events-none" />
                  <input
                    type="text"
                    placeholder="Поиск по треку или исполнителю…"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    className="w-full pl-9 pr-9 py-2.5 rounded-xl bg-surface-container text-on-surface text-sm placeholder:text-on-surface-variant/50 outline-none focus:ring-1 focus:ring-primary/50"
                  />
                  {searchQuery && (
                    <button
                      onClick={() => setSearchQuery('')}
                      className="absolute right-3 top-1/2 -translate-y-1/2 text-on-surface-variant hover:text-white"
                    >
                      <X className="w-4 h-4" />
                    </button>
                  )}
                </div>

                {filteredTracks.length === 0 ? (
                  <p className="text-center text-on-surface-variant text-sm pt-12">Ничего не найдено</p>
                ) : (
                  <div className="flex-1 min-h-0" style={{ transform: 'translateZ(0)', backfaceVisibility: 'hidden' }}>
                    <Virtuoso
                      style={{ height: '100%' }}
                      overscan={300}
                      data={filteredTracks}
                      computeItemKey={(_, item) => item.id}
                      itemContent={(_, track) => (
                        <div className="px-4 pb-2 max-w-2xl mx-auto">
                          <TrackItem
                            track={track}
                            isActive={playingTrackId === track.id}
                            isPlaying={playingTrackId === track.id && isPlaying}
                            onPlay={(t) => handlePlayFromList(t, filteredTracks)}
                            onDelete={requestDeleteTrack}
                            onAddToPlaylist={setPlaylistSheetTrack}
                          />
                        </div>
                      )}
                    />
                  </div>
                )}
              </>
            )}
          </>
        )}
      </main>

      {!authRequired && !isPlayerOpen && currentTrack && (
        <PlayerBar
          track={currentTrack}
          isPlaying={isPlaying}
          currentTime={currentTime}
          totalDuration={totalDuration}
          onTogglePlay={togglePlay}
          onPrev={handlePrev}
          onNext={() => handleNext(false)}
          onSeek={handleSeek}
          onOpenPlayer={() => setIsPlayerOpen(true)}
          buffering={buffering}
          volume={volume}
          onVolumeChange={handleVolumeChange}
          onToggleMute={handleToggleMute}
        />
      )}

      {!authRequired && (
        <BottomNav
          activeTab={activeTab}
          onTabChange={(tab) => {
            setActiveTab(tab);
            if (tab !== 'playlists') setSelectedPlaylistId(null);
          }}
          favoritesCount={favoriteTracks.length}
        />
      )}

      <AnimatePresence>
        {isPlayerOpen && currentTrack && (
          <FullPlayer
            track={currentTrack}
            isPlaying={isPlaying}
            currentTime={currentTime}
            totalDuration={totalDuration}
            onTogglePlay={togglePlay}
            onPrev={handlePrev}
            onNext={() => handleNext(false)}
            onSeek={handleSeek}
            onClose={() => setIsPlayerOpen(false)}
            onRequestDelete={requestDeleteTrack}
            onToggleFavorite={handleToggleFavorite}
            onOpenPlaylistSheet={setPlaylistSheetTrack}
            isShuffle={isShuffle}
            repeatMode={repeatMode}
            onToggleShuffle={handleToggleShuffle}
            onToggleRepeat={handleToggleRepeat}
            onUpdateMeta={handleUpdateMeta}
            onNotify={showToast}
            buffering={buffering}
            volume={volume}
            onVolumeChange={handleVolumeChange}
            onToggleMute={handleToggleMute}
          />
        )}
      </AnimatePresence>

      {playlistSheetTrack && (
        <PlaylistSheet
          track={playlistSheetTrack}
          playlists={playlists}
          onClose={() => setPlaylistSheetTrack(null)}
          onToggleTrackInPlaylist={handleToggleTrackInPlaylist}
          onCreatePlaylistWithTrack={handleCreatePlaylistWithTrack}
        />
      )}

      {confirmState && (
        <div
          className="fixed inset-0 z-[130] bg-black/65 backdrop-blur-sm flex items-center justify-center px-6"
          onClick={() => setConfirmState(null)}
        >
          <div
            className="w-full max-w-sm bg-surface-container-high rounded-2xl p-5 flex flex-col gap-3 border border-white/10"
            onClick={(e) => e.stopPropagation()}
          >
            <p className="text-base font-semibold text-on-surface text-center leading-snug break-words">
              {confirmState.message}
            </p>
            <div className="flex gap-3 pt-1">
              <button
                type="button"
                onClick={() => setConfirmState(null)}
                className="flex-1 py-2.5 rounded-xl bg-surface-container hover:bg-white/10 text-on-surface-variant font-semibold text-sm transition-colors cursor-pointer"
              >
                Отмена
              </button>
              <button
                type="button"
                onClick={() => {
                  const fn = confirmState.onConfirm;
                  setConfirmState(null);
                  fn();
                }}
                className="flex-1 py-2.5 rounded-xl bg-red-500/90 hover:bg-red-500 text-white font-semibold text-sm transition-colors cursor-pointer"
              >
                {confirmState.confirmLabel}
              </button>
            </div>
            {confirmState.secondaryLabel && confirmState.onSecondaryConfirm && (
              <button
                type="button"
                onClick={() => {
                  const fn = confirmState.onSecondaryConfirm!;
                  setConfirmState(null);
                  fn();
                }}
                className="w-full py-2.5 rounded-xl bg-red-500/15 hover:bg-red-500/25 border border-red-500/30 text-red-300 font-semibold text-xs transition-colors cursor-pointer"
              >
                {confirmState.secondaryLabel}
              </button>
            )}
          </div>
        </div>
      )}

      {toastMsg && (
        <div className="fixed top-20 left-1/2 -translate-x-1/2 z-[140] px-4 py-2 rounded-full bg-surface-container-highest/95 border border-white/10 text-xs font-semibold text-on-surface shadow-xl pointer-events-none text-center max-w-[90vw]">
          {toastMsg}
        </div>
      )}

      <div className="fixed inset-0 pointer-events-none -z-10 overflow-hidden">
        <div className="absolute top-[-10%] right-[-5%] w-[60vw] h-[60vw] bg-primary/10 rounded-full" />
        <div className="absolute bottom-[-10%] left-[-5%] w-[80vw] h-[80vw] bg-secondary-container/10 rounded-full" />
      </div>
    </div>
  );
}
