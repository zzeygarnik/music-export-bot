import type { Playlist, Track } from '../types';
import { formatDuration, mapSource } from './utils';

export interface ApiTrack {
  file_id: string;
  artist: string;
  title: string;
  source: string;
  duration: number | null;
  thumb_id: string;
  custom_title?: string;
  custom_artist?: string;
  custom_cover_path?: string;
  is_favorite?: boolean;
}

export interface ApiPlaylist {
  id: number;
  name: string;
  created_at: string | null;
  file_ids: string[];
  track_count: number;
}

export function getInitData(): string {
  return window.Telegram?.WebApp?.initData ?? '';
}

export function buildStreamUrl(fileId: string): string {
  return `/api/player/stream/${encodeURIComponent(fileId)}`;
}

export function buildThumbUrl(
  thumbId: string,
  fileId: string,
  customCoverPath?: string,
  cacheBust?: number,
): string {
  if (!thumbId && !customCoverPath) return '';
  const pathId = thumbId || fileId;
  const params = new URLSearchParams({ fid: fileId });
  if (customCoverPath || cacheBust) {
    params.set('t', String(cacheBust ?? Date.now()));
  }
  return `/api/player/thumb/${encodeURIComponent(pathId)}?${params.toString()}`;
}

let inflightSession: Promise<boolean> | null = null;

export async function refreshPlayerSession(): Promise<boolean> {
  if (inflightSession) return inflightSession;
  const initData = getInitData();
  if (!initData) return false;
  inflightSession = (async () => {
    try {
      const res = await fetch('/api/player/session', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-Tg-Init-Data': initData },
      });
      return res.ok;
    } catch {
      return false;
    } finally {
      inflightSession = null;
    }
  })();
  return inflightSession;
}

async function apiFetch(input: string, init: RequestInit = {}, retryAuth = true): Promise<Response> {
  const headers = new Headers(init.headers ?? {});
  const initData = getInitData();
  if (initData && !headers.has('X-Tg-Init-Data')) {
    headers.set('X-Tg-Init-Data', initData);
  }
  const res = await fetch(input, {
    ...init,
    credentials: 'same-origin',
    headers,
  });
  if (res.status === 401 && retryAuth && initData) {
    const ok = await refreshPlayerSession();
    if (ok) {
      return apiFetch(input, init, false);
    }
  }
  return res;
}

export class AuthRequiredError extends Error {
  constructor() {
    super('unauthorized');
    this.name = 'AuthRequiredError';
  }
}

export async function fetchTracks(): Promise<Track[]> {
  const res = await apiFetch('/api/player/tracks?limit=500');
  if (res.status === 401) throw new AuthRequiredError();
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data: ApiTrack[] = await res.json();
  return data.map((t) => ({
    id: t.file_id,
    title: t.custom_title || t.title || 'Неизвестный трек',
    artist: t.custom_artist || t.artist || 'Неизвестный исполнитель',
    duration: formatDuration(t.duration),
    durationSec: t.duration && t.duration > 0 ? t.duration : 0,
    coverUrl: buildThumbUrl(t.thumb_id, t.file_id, t.custom_cover_path),
    source: mapSource(t.source),
    isFavorite: Boolean(t.is_favorite),
  }));
}

export async function createMagicLinkApi(): Promise<string | null> {
  const res = await apiFetch('/api/player/magic', { method: 'POST' });
  if (!res.ok) return null;
  try {
    const data = await res.json();
    return typeof data.url === 'string' ? data.url : null;
  } catch {
    return null;
  }
}

const coverDataCache = new Map<string, string>();

/** Fetch an authenticated cover URL and convert it to a data: URL so Chrome's Android
 * MediaSession always receives a crisp decoded Bitmap (for lockscreen & WallPaperPlus). */
export async function fetchCoverDataUrl(coverUrl: string): Promise<string | null> {
  if (!coverUrl) return null;
  const cached = coverDataCache.get(coverUrl);
  if (cached) return cached;
  try {
    const res = await fetch(coverUrl, { credentials: 'same-origin' });
    if (!res.ok) return null;
    const blob = await res.blob();
    const dataUrl = await new Promise<string | null>((resolve) => {
      const reader = new FileReader();
      reader.onloadend = () => resolve(typeof reader.result === 'string' ? reader.result : null);
      reader.onerror = () => resolve(null);
      reader.readAsDataURL(blob);
    });
    if (dataUrl) {
      if (coverDataCache.size >= 30) {
        const first = coverDataCache.keys().next().value;
        if (first) coverDataCache.delete(first);
      }
      coverDataCache.set(coverUrl, dataUrl);
    }
    return dataUrl;
  } catch {
    return null;
  }
}

export async function deleteTrackApi(fileId: string): Promise<boolean> {
  const res = await apiFetch(`/api/player/tracks/${encodeURIComponent(fileId)}`, {
    method: 'DELETE',
  });
  return res.ok;
}

export async function updateTrackMetaApi(
  fileId: string,
  formData: FormData,
): Promise<{ ok: boolean; ts?: number }> {
  const res = await apiFetch(`/api/player/tracks/${encodeURIComponent(fileId)}/meta`, {
    method: 'POST',
    body: formData,
  });
  if (!res.ok) return { ok: false };
  try {
    const data = await res.json();
    return { ok: true, ts: data.ts };
  } catch {
    return { ok: true };
  }
}

export async function setFavoriteApi(fileId: string, favorite: boolean): Promise<boolean> {
  const res = await apiFetch(`/api/player/favorites/${encodeURIComponent(fileId)}`, {
    method: favorite ? 'POST' : 'DELETE',
  });
  return res.ok;
}

function mapPlaylist(p: ApiPlaylist): Playlist {
  return {
    id: p.id,
    name: p.name,
    createdAt: p.created_at,
    fileIds: p.file_ids ?? [],
    trackCount: p.track_count ?? (p.file_ids?.length ?? 0),
  };
}

export async function fetchPlaylists(): Promise<Playlist[]> {
  const res = await apiFetch('/api/player/playlists');
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data: ApiPlaylist[] = await res.json();
  return data.map(mapPlaylist);
}

export async function createPlaylistApi(name: string): Promise<Playlist | null> {
  const res = await apiFetch('/api/player/playlists', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) return null;
  const data: ApiPlaylist = await res.json();
  return mapPlaylist(data);
}

export async function renamePlaylistApi(playlistId: number, name: string): Promise<boolean> {
  const res = await apiFetch(`/api/player/playlists/${playlistId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
  return res.ok;
}

export async function deletePlaylistApi(playlistId: number): Promise<boolean> {
  const res = await apiFetch(`/api/player/playlists/${playlistId}`, {
    method: 'DELETE',
  });
  return res.ok;
}

export async function addTrackToPlaylistApi(playlistId: number, fileId: string): Promise<boolean> {
  const res = await apiFetch(`/api/player/playlists/${playlistId}/tracks`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ file_id: fileId }),
  });
  return res.ok;
}

export async function removeTrackFromPlaylistApi(playlistId: number, fileId: string): Promise<boolean> {
  const res = await apiFetch(
    `/api/player/playlists/${playlistId}/tracks/${encodeURIComponent(fileId)}`,
    { method: 'DELETE' },
  );
  return res.ok;
}

export async function probeStreamStatus(url: string): Promise<number> {
  try {
    const res = await fetch(url, {
      method: 'HEAD',
      credentials: 'same-origin',
    });
    return res.status;
  } catch {
    return 0;
  }
}

export async function startImportApi(): Promise<{ ok: boolean; status: number }> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 8000);
  try {
    const res = await apiFetch('/api/player/import/start', {
      method: 'POST',
      signal: ctrl.signal,
    });
    return { ok: res.ok, status: res.status };
  } finally {
    clearTimeout(timer);
  }
}
