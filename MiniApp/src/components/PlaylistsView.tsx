import { useState } from 'react';
import { Virtuoso } from 'react-virtuoso';
import { ArrowLeft, ListMusic, Pencil, Play, Plus, Trash2 } from 'lucide-react';
import type { Playlist, Track } from '../types';
import { pluralTracks } from '../lib/utils';
import { TrackItem } from './TrackItem';

interface PlaylistsViewProps {
  playlists: Playlist[];
  tracksById: Map<string, Track>;
  selectedPlaylistId: number | null;
  onSelectPlaylist: (id: number | null) => void;
  playingTrackId: string | null;
  isPlaying: boolean;
  onPlayTrack: (track: Track, queue: Track[]) => void;
  onCreatePlaylist: (name: string) => Promise<void>;
  onRenamePlaylist: (playlistId: number, name: string) => Promise<void>;
  onDeletePlaylist: (playlist: Playlist) => void;
  onRemoveTrackFromPlaylist: (playlistId: number, fileId: string) => Promise<void>;
  onOpenPlaylistSheet: (track: Track) => void;
}

export function PlaylistsView({
  playlists,
  tracksById,
  selectedPlaylistId,
  onSelectPlaylist,
  playingTrackId,
  isPlaying,
  onPlayTrack,
  onCreatePlaylist,
  onRenamePlaylist,
  onDeletePlaylist,
  onRemoveTrackFromPlaylist,
  onOpenPlaylistSheet,
}: PlaylistsViewProps) {
  const [nameModal, setNameModal] = useState<{ mode: 'create' | 'rename'; playlistId?: number; value: string } | null>(null);
  const [saving, setSaving] = useState(false);

  const selected = selectedPlaylistId != null ? playlists.find((p) => p.id === selectedPlaylistId) ?? null : null;

  const submitName = async () => {
    if (!nameModal || saving) return;
    const trimmed = nameModal.value.trim();
    if (!trimmed) return;
    setSaving(true);
    try {
      if (nameModal.mode === 'create') {
        await onCreatePlaylist(trimmed);
      } else if (nameModal.playlistId != null) {
        await onRenamePlaylist(nameModal.playlistId, trimmed);
      }
      setNameModal(null);
    } finally {
      setSaving(false);
    }
  };

  const renderModal = () =>
    nameModal && (
      <div
        className="fixed inset-0 z-[120] bg-black/60 backdrop-blur-sm flex items-end justify-center"
        onClick={() => setNameModal(null)}
      >
        <div
          className="w-full max-w-lg bg-surface-container-high rounded-t-3xl p-6 flex flex-col gap-4"
          onClick={(e) => e.stopPropagation()}
        >
          <p className="text-sm font-semibold text-on-surface-variant uppercase tracking-widest">
            {nameModal.mode === 'create' ? 'Новый плейлист' : 'Переименовать плейлист'}
          </p>
          <input
            autoFocus
            maxLength={80}
            value={nameModal.value}
            onChange={(e) => setNameModal({ ...nameModal, value: e.target.value })}
            onKeyDown={(e) => {
              if (e.key === 'Enter') submitName();
              if (e.key === 'Escape') setNameModal(null);
            }}
            placeholder="Название плейлиста…"
            className="w-full bg-surface-container text-on-surface text-base rounded-xl px-4 py-3 outline-none focus:ring-2 focus:ring-primary/60"
          />
          <div className="flex gap-3">
            <button
              onClick={() => setNameModal(null)}
              className="flex-1 py-3 rounded-xl bg-surface-container text-on-surface-variant font-semibold"
            >
              Отмена
            </button>
            <button
              onClick={submitName}
              disabled={saving || !nameModal.value.trim()}
              className="flex-1 py-3 rounded-xl bg-primary text-on-primary font-semibold disabled:opacity-40"
            >
              {saving ? 'Сохраняю…' : nameModal.mode === 'create' ? 'Создать' : 'Сохранить'}
            </button>
          </div>
        </div>
      </div>
    );

  if (selected) {
    const plTracks: Track[] = selected.fileIds
      .map((id) => tracksById.get(id))
      .filter((t): t is Track => Boolean(t));

    return (
      <div className="flex-1 flex flex-col min-h-0">
        <div className="px-4 pb-3 max-w-2xl w-full mx-auto flex items-center gap-3 shrink-0">
          <button
            onClick={() => onSelectPlaylist(null)}
            className="w-9 h-9 rounded-full bg-surface-container flex items-center justify-center text-on-surface hover:bg-white/10 active:scale-90 transition-all shrink-0"
            title="Назад к плейлистам"
          >
            <ArrowLeft className="w-5 h-5" />
          </button>
          <div className="flex-1 min-w-0">
            <h2 className="text-lg font-bold text-on-surface truncate">{selected.name}</h2>
            <p className="text-xs text-on-surface-variant">{pluralTracks(plTracks.length)}</p>
          </div>
          {plTracks.length > 0 && (
            <button
              onClick={() => onPlayTrack(plTracks[0], plTracks)}
              className="px-3.5 py-2 rounded-full bg-primary text-on-primary text-xs font-bold flex items-center gap-1.5 active:scale-95 transition-transform shrink-0"
            >
              <Play className="w-3.5 h-3.5 fill-current" />
              Слушать
            </button>
          )}
          <button
            onClick={() => setNameModal({ mode: 'rename', playlistId: selected.id, value: selected.name })}
            title="Переименовать"
            className="w-8 h-8 rounded-full flex items-center justify-center text-on-surface-variant hover:text-white hover:bg-white/10 shrink-0"
          >
            <Pencil className="w-4 h-4" />
          </button>
          <button
            onClick={() => onDeletePlaylist(selected)}
            title="Удалить плейлист"
            className="w-8 h-8 rounded-full flex items-center justify-center text-on-surface-variant hover:text-red-400 hover:bg-red-500/10 shrink-0"
          >
            <Trash2 className="w-4 h-4" />
          </button>
        </div>

        {plTracks.length === 0 ? (
          <div className="flex flex-col items-center gap-3 pt-16 text-on-surface-variant px-8 text-center">
            <ListMusic className="w-12 h-12 opacity-30" />
            <p className="text-sm font-medium">В этом плейлисте пока нет треков</p>
            <p className="text-xs opacity-70">Нажми «+» рядом с любым треком в библиотеке, чтобы добавить его сюда</p>
          </div>
        ) : (
          <div className="flex-1 min-h-0" style={{ transform: 'translateZ(0)', backfaceVisibility: 'hidden' }}>
            <Virtuoso
              style={{ height: '100%' }}
              overscan={300}
              data={plTracks}
              computeItemKey={(_, item) => item.id}
              itemContent={(_, track) => (
                <div className="px-4 pb-2 max-w-2xl mx-auto">
                  <TrackItem
                    track={track}
                    isActive={playingTrackId === track.id}
                    isPlaying={playingTrackId === track.id && isPlaying}
                    onPlay={(t) => onPlayTrack(t, plTracks)}
                    onDelete={(t) => {
                      onRemoveTrackFromPlaylist(selected.id, t.id);
                    }}
                    onAddToPlaylist={onOpenPlaylistSheet}
                    deleteTitle="Убрать из плейлиста"
                  />
                </div>
              )}
            />
          </div>
        )}
        {renderModal()}
      </div>
    );
  }

  return (
    <div className="flex-1 flex flex-col min-h-0 overflow-y-auto px-4 max-w-2xl w-full mx-auto">
      <div className="flex items-center justify-between mb-3 shrink-0">
        <h2 className="text-base font-bold text-on-surface">Мои плейлисты</h2>
        <button
          onClick={() => setNameModal({ mode: 'create', value: '' })}
          className="px-3.5 py-2 rounded-xl bg-primary/15 hover:bg-primary/25 text-primary text-xs font-semibold flex items-center gap-1.5 active:scale-95 transition-all"
        >
          <Plus className="w-4 h-4" />
          Новый плейлист
        </button>
      </div>

      {playlists.length === 0 ? (
        <div className="flex flex-col items-center gap-3 pt-16 text-on-surface-variant text-center px-6">
          <ListMusic className="w-12 h-12 opacity-30" />
          <p className="text-base font-semibold">Плейлистов пока нет</p>
          <p className="text-xs opacity-70">Создай подборку и добавляй в неё любимые треки</p>
        </div>
      ) : (
        <div className="flex flex-col gap-2.5 pb-4">
          {playlists.map((pl) => {
            const firstTrack = pl.fileIds.map((id) => tracksById.get(id)).find(Boolean);
            const liveCount = pl.fileIds.filter((id) => tracksById.has(id)).length;
            return (
              <div
                key={pl.id}
                onClick={() => onSelectPlaylist(pl.id)}
                className="glass hover:bg-white/5 rounded-2xl p-3.5 flex items-center gap-3.5 cursor-pointer transition-colors"
              >
                <div className="w-14 h-14 rounded-xl overflow-hidden bg-gradient-to-br from-primary-container/40 to-secondary-container/40 flex items-center justify-center shrink-0 border border-white/10">
                  {firstTrack?.coverUrl ? (
                    <img src={firstTrack.coverUrl} alt={pl.name} className="w-full h-full object-cover" />
                  ) : (
                    <ListMusic className="w-6 h-6 text-primary/70" />
                  )}
                </div>
                <div className="flex-1 min-w-0">
                  <p className="text-base font-semibold text-on-surface truncate">{pl.name}</p>
                  <p className="text-xs text-on-surface-variant mt-0.5">{pluralTracks(liveCount)}</p>
                </div>
                <div className="flex items-center gap-1 shrink-0" onClick={(e) => e.stopPropagation()}>
                  <button
                    onClick={() => setNameModal({ mode: 'rename', playlistId: pl.id, value: pl.name })}
                    title="Переименовать"
                    className="w-8 h-8 rounded-full flex items-center justify-center text-on-surface-variant hover:text-white hover:bg-white/10"
                  >
                    <Pencil className="w-4 h-4" />
                  </button>
                  <button
                    onClick={() => onDeletePlaylist(pl)}
                    title="Удалить плейлист"
                    className="w-8 h-8 rounded-full flex items-center justify-center text-on-surface-variant hover:text-red-400 hover:bg-red-500/10"
                  >
                    <Trash2 className="w-4 h-4" />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
      {renderModal()}
    </div>
  );
}
