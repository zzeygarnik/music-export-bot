import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AnimatePresence } from 'motion/react';
import { Virtuoso } from 'react-virtuoso';
import { Heart, ListPlus, Search, X } from 'lucide-react';
import type { Playlist, RepeatMode, TabId, Track } from './types';
import {
  addTrackToPlaylistApi,
  buildStreamUrl,
  createPlaylistApi,
  deletePlaylistApi,
  deleteTrackApi,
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

interface ConfirmState {
  message: string;
  confirmLabel: string;
  onConfirm: () => void;
}

export default function App() {
  const [tracks, setTracks] = useState<Track[]>([]);
  const [playlists, setPlaylists] = useState<Playlist[]>([]);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<TabId>('library');
  const [selectedPlaylistId, setSelectedPlaylistId] = useState<number | null>(null);
  const [searchQuery, setSearchQuery] = useState('');

  // Playback state keyed strictly by track.id (eliminates index-shift bugs on delete/filter/refresh)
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
    toastTimerRef.current = setTimeout(() => setToastMsg(null), 2600);
  }, []);

  const askConfirm = useCallback((message: string, confirmLabel: string, onConfirm: () => void) => {
    const tg = window.Telegram?.WebApp;
    if (tg?.showConfirm) {
      tg.showConfirm(message, (ok) => {
        if (ok) onConfirm();
      });
      return;
    }
    setConfirmState({ message, confirmLabel, onConfirm });
  }, []);

  // Stable refs for engine / MediaSession callbacks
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
  const retriedAuthIdsRef = useRef<Set<string>>(new Set());
  const handleNextRef = useRef<() => void>(() => {});
  const handlePrevRef = useRef<() => void>(() => {});
  const playTrackByIdRef = useRef<(trackId: string, queue?: string[]) => Promise<void>>(async () => {});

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
  // Media Session metadata
  // ------------------------------------------------------------------
  const updateMediaSession = useCallback((track: Track) => {
    if (!('mediaSession' in navigator)) return;
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      artwork: track.coverUrl
        ? [{ src: track.coverUrl, sizes: '512x512', type: 'image/jpeg' }]
        : [],
    });
  }, []);

  // ------------------------------------------------------------------
  // Prewarm next track in active queue (keyed strictly by track.id)
  // ------------------------------------------------------------------
  const prewarmNext = useCallback((trackId: string, queue: string[]) => {
    if (isShuffleRef.current || queue.length < 2) return;
    const idx = queue.indexOf(trackId);
    if (idx < 0) return;
    const nextId = queue[(idx + 1) % queue.length];
    if (nextId && nextId !== trackId) {
      audioEngine.prewarm(nextId, buildStreamUrl(nextId));
    }
  }, []);

  // ------------------------------------------------------------------
  // Core playback
  // ------------------------------------------------------------------
  const playTrackById = useCallback(
    async (trackId: string, explicitQueue?: string[]) => {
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
        const started = await audioEngine.playTrack(track.id, buildStreamUrl(track.id));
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

  const handleNext = useCallback(() => {
    const queue = getEffectiveQueue();
    if (queue.length === 0) return;
    hapticImpact('light');
    const curId = playingTrackIdRef.current;
    if (curId) {
      shuffleHistoryRef.current = [...shuffleHistoryRef.current.slice(-49), curId];
    }
    if (isShuffleRef.current && queue.length > 1) {
      const candidates = queue.filter((id) => id !== curId);
      const nextId = candidates[Math.floor(Math.random() * candidates.length)];
      playTrackById(nextId, queue);
      return;
    }
    const idx = curId ? queue.indexOf(curId) : -1;
    const nextId = queue[(idx + 1) % queue.length];
    playTrackById(nextId, queue);
  }, [getEffectiveQueue, playTrackById]);

  const handlePrev = useCallback(() => {
    const queue = getEffectiveQueue();
    if (queue.length === 0) return;
    hapticImpact('light');
    // Restart current track if > 3 seconds in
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

  const handleSeek = useCallback((progress: number) => {
    const dur = audioEngine.duration || totalDuration;
    if (dur <= 0) return;
    const t = Math.max(0, Math.min(1, progress)) * dur;
    audioEngine.seek(t);
    setCurrentTime(t);
  }, [totalDuration]);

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
    setIsShuffle((v) => !v);
  }, []);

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
        handleNextRef.current();
      }
    };
    audioEngine.onError = async (trackId, url) => {
      if (playingTrackIdRef.current !== trackId) return;
      const status = await probeStreamStatus(url);
      if (status === 401 && !retriedAuthIdsRef.current.has(trackId)) {
        retriedAuthIdsRef.current.add(trackId);
        const ok = await refreshPlayerSession();
        if (ok && playingTrackIdRef.current === trackId) {
          playTrackByIdRef.current(trackId).catch(() => {});
          return;
        }
      }
      if (status === 404 || status === 410) {
        setTracks((prev) => prev.filter((t) => t.id !== trackId));
        setQueueIds((prev) => prev.filter((id) => id !== trackId));
        showToast('Трек недоступен и убран из списка');
        setTimeout(() => handleNextRef.current(), 150);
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
  // Media Session handlers & state sync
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
    ms.setActionHandler('nexttrack', () => handleNextRef.current());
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
    if (!bb) return;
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
  // Initial session bootstrap + library/playlists loading
  // ------------------------------------------------------------------
  useEffect(() => {
    const syncViewport = () => {
      const h = window.Telegram?.WebApp?.viewportHeight;
      if (h) document.documentElement.style.setProperty('--tg-viewport-height', `${h}px`);
    };

    const loadAll = async (silent = false) => {
      const tg = window.Telegram?.WebApp;
      if (tg) {
        tg.ready();
        tg.expand();
        syncViewport();
      }
      const initData = getInitData();
      if (!initData) {
        setLoading(false);
        return;
      }

      if (!silent && tracksRef.current.length === 0) setLoading(true);
      try {
        await refreshPlayerSession();
        const [loadedTracks, loadedPlaylists] = await Promise.all([
          fetchTracks(),
          fetchPlaylists().catch(() => [] as Playlist[]),
        ]);
        setTracks(loadedTracks);
        setPlaylists(loadedPlaylists);
        if (playingTrackIdRef.current && !loadedTracks.some((t) => t.id === playingTrackIdRef.current)) {
          setPlayingTrackId(null);
        }
      } catch {
        if (!silent) showToast('Не удалось загрузить библиотеку');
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
  // Library, Favorites & Playlists mutations
  // ------------------------------------------------------------------
  const executeDeleteTrack = useCallback(
    (fileId: string) => {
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
      deleteTrackApi(fileId).catch(() => {});
    },
    [showToast],
  );

  const requestDeleteTrack = useCallback(
    (track: Track) => {
      askConfirm(`Удалить «${track.title}» из библиотеки?`, 'Удалить', () => {
        executeDeleteTrack(track.id);
      });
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
    if (!getInitData()) {
      showToast('Открой мини-приложение из Telegram');
      return;
    }
    try {
      const res = await startImportApi();
      if (!res.ok) {
        showToast(`Ошибка сервера (${res.status})`);
        return;
      }
      tg?.close();
    } catch {
      showToast('Не удалось запустить импорт');
    }
  }, [showToast]);

  return (
    <div className="h-full flex flex-col bg-surface overflow-x-hidden">
      <header className="fixed top-0 w-full z-50 flex items-center justify-between px-4 h-16 bg-[#0d0d14]/95 border-b border-white/5">
        <div className="w-10" />
        <div className="text-2xl font-black bg-gradient-to-r from-primary to-secondary-container bg-clip-text text-transparent tracking-tight">
          ZGRNK Music
        </div>
        <div className="w-10 flex justify-end">
          <button
            onClick={handleImportClick}
            title="Добавить треки через бота"
            className="w-8 h-8 rounded-full bg-primary/15 hover:bg-primary/30 active:scale-95 flex items-center justify-center transition-all"
          >
            <ListPlus className="w-4 h-4 text-primary" />
          </button>
        </div>
      </header>

      <main id="track-scroll" className="flex-1 flex flex-col pt-20 pb-44 overflow-hidden">
        {loading && (
          <p className="text-center text-on-surface-variant text-sm pt-8">Загружаем треки…</p>
        )}

        {!loading && activeTab === 'playlists' && (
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

        {!loading && activeTab !== 'playlists' && (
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

      {!isPlayerOpen && currentTrack && (
        <PlayerBar
          track={currentTrack}
          isPlaying={isPlaying}
          currentTime={currentTime}
          totalDuration={totalDuration}
          onTogglePlay={togglePlay}
          onPrev={handlePrev}
          onNext={handleNext}
          onSeek={handleSeek}
          onOpenPlayer={() => setIsPlayerOpen(true)}
          buffering={buffering}
          volume={volume}
          onVolumeChange={handleVolumeChange}
          onToggleMute={handleToggleMute}
        />
      )}

      <BottomNav
        activeTab={activeTab}
        onTabChange={(tab) => {
          setActiveTab(tab);
          if (tab !== 'playlists') setSelectedPlaylistId(null);
        }}
        favoritesCount={favoriteTracks.length}
      />

      <AnimatePresence>
        {isPlayerOpen && currentTrack && (
          <FullPlayer
            track={currentTrack}
            isPlaying={isPlaying}
            currentTime={currentTime}
            totalDuration={totalDuration}
            onTogglePlay={togglePlay}
            onPrev={handlePrev}
            onNext={handleNext}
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
            className="w-full max-w-sm bg-surface-container-high rounded-2xl p-5 flex flex-col gap-4 border border-white/10"
            onClick={(e) => e.stopPropagation()}
          >
            <p className="text-base font-semibold text-on-surface text-center">{confirmState.message}</p>
            <div className="flex gap-3">
              <button
                onClick={() => setConfirmState(null)}
                className="flex-1 py-2.5 rounded-xl bg-surface-container text-on-surface-variant font-semibold text-sm"
              >
                Отмена
              </button>
              <button
                onClick={() => {
                  const fn = confirmState.onConfirm;
                  setConfirmState(null);
                  fn();
                }}
                className="flex-1 py-2.5 rounded-xl bg-red-500/90 text-white font-semibold text-sm"
              >
                {confirmState.confirmLabel}
              </button>
            </div>
          </div>
        </div>
      )}

      {toastMsg && (
        <div className="fixed top-20 left-1/2 -translate-x-1/2 z-[140] px-4 py-2 rounded-full bg-surface-container-highest/95 border border-white/10 text-xs font-semibold text-on-surface shadow-xl pointer-events-none">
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
