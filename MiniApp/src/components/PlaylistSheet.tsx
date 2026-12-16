import { useState } from 'react';
import { Check, ListMusic, Plus, X } from 'lucide-react';
import type { Playlist, Track } from '../types';
import { pluralTracks } from '../lib/utils';

interface PlaylistSheetProps {
  track: Track;
  playlists: Playlist[];
  onClose: () => void;
  onToggleTrackInPlaylist: (playlistId: number, fileId: string, inPlaylist: boolean) => Promise<void>;
  onCreatePlaylistWithTrack: (name: string, fileId: string) => Promise<void>;
}

export function PlaylistSheet({
  track,
  playlists,
  onClose,
  onToggleTrackInPlaylist,
  onCreatePlaylistWithTrack,
}: PlaylistSheetProps) {
  const [newName, setNewName] = useState('');
  const [busy, setBusy] = useState(false);

  const handleCreate = async () => {
    const trimmed = newName.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    try {
      await onCreatePlaylistWithTrack(trimmed, track.id);
      setNewName('');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-[120] bg-black/60 backdrop-blur-sm flex items-end justify-center"
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg bg-surface-container-high rounded-t-3xl p-5 pb-7 flex flex-col gap-4 max-h-[75vh]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between">
          <div className="min-w-0 pr-3">
            <h3 className="text-base font-bold text-on-surface">Добавить в плейлист</h3>
            <p className="text-xs text-on-surface-variant truncate mt-0.5">
              {track.artist} — {track.title}
            </p>
          </div>
          <button
            onClick={onClose}
            className="w-8 h-8 rounded-full flex items-center justify-center bg-white/5 hover:bg-white/15 text-on-surface-variant"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex gap-2">
          <input
            type="text"
            value={newName}
            maxLength={80}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') handleCreate();
            }}
            placeholder="Новый плейлист…"
            className="flex-1 bg-surface-container text-on-surface text-sm rounded-xl px-3.5 py-2.5 outline-none focus:ring-1 focus:ring-primary/60 placeholder:text-on-surface-variant/50"
          />
          <button
            onClick={handleCreate}
            disabled={busy || !newName.trim()}
            className="px-4 py-2.5 rounded-xl bg-primary text-on-primary text-sm font-semibold flex items-center gap-1.5 disabled:opacity-40 active:scale-95 transition-transform"
          >
            <Plus className="w-4 h-4" />
            Создать
          </button>
        </div>

        <div className="overflow-y-auto flex flex-col gap-2 pr-0.5">
          {playlists.length === 0 ? (
            <p className="text-center text-sm text-on-surface-variant py-6">
              Плейлистов пока нет — создай первый выше
            </p>
          ) : (
            playlists.map((pl) => {
              const inPl = pl.fileIds.includes(track.id);
              return (
                <button
                  key={pl.id}
                  onClick={() => onToggleTrackInPlaylist(pl.id, track.id, inPl)}
                  className="flex items-center gap-3 p-3 rounded-xl bg-surface-container hover:bg-white/10 transition-colors text-left"
                >
                  <div className="w-10 h-10 rounded-lg bg-primary/15 flex items-center justify-center shrink-0">
                    <ListMusic className="w-5 h-5 text-primary" />
                  </div>
                  <div className="flex-1 min-w-0">
                    <p className="text-sm font-semibold text-on-surface truncate">{pl.name}</p>
                    <p className="text-xs text-on-surface-variant">{pluralTracks(pl.trackCount)}</p>
                  </div>
                  <div
                    className={`w-6 h-6 rounded-full border flex items-center justify-center transition-colors ${
                      inPl
                        ? 'bg-primary border-primary text-on-primary'
                        : 'border-white/25 text-transparent'
                    }`}
                  >
                    <Check className="w-3.5 h-3.5" />
                  </div>
                </button>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
