import { memo, useEffect, useRef, useState } from 'react';
import { animate, motion, PanInfo, useMotionValue } from 'motion/react';
import { BarChart3, Heart, ListPlus, Trash2 } from 'lucide-react';
import type { Track } from '../types';
import { cn } from '../lib/utils';

interface TrackItemProps {
  track: Track;
  isActive: boolean;
  isPlaying: boolean;
  onPlay: (track: Track) => void;
  onDelete: (track: Track) => void;
  onAddToPlaylist: (track: Track) => void;
  deleteTitle?: string;
}

export const TrackItem = memo(function TrackItem({
  track,
  isActive,
  isPlaying,
  onPlay,
  onDelete,
  onAddToPlaylist,
  deleteTitle = 'Удалить трек',
}: TrackItemProps) {
  const xMV = useMotionValue(0);
  const dragging = useRef(false);
  const [imgErr, setImgErr] = useState(false);
  const [imgLoaded, setImgLoaded] = useState(false);

  // Reset image & swipe state when Virtuoso recycles this row for a different track.
  useEffect(() => {
    setImgErr(false);
    setImgLoaded(false);
    xMV.set(0);
    dragging.current = false;
  }, [track.id, track.coverUrl, xMV]);

  const REVEAL = -80;

  const snapTo = (target: number) =>
    animate(xMV, target, { type: 'spring', stiffness: 600, damping: 40, mass: 0.4 });

  const handleDragEnd = (_: unknown, info: PanInfo) => {
    const flickOpen = info.velocity.x < -200;
    const flickClose = info.velocity.x > 200;
    const currentX = xMV.get();
    const pastHalf = currentX < REVEAL / 2;
    snapTo(flickClose ? 0 : flickOpen || pastHalf ? REVEAL : 0);
    setTimeout(() => {
      dragging.current = false;
    }, 50);
  };

  return (
    <div
      className="group relative rounded-xl overflow-hidden"
      style={{ transform: 'translateZ(0)', backfaceVisibility: 'hidden' }}
    >
      <button
        type="button"
        onPointerDown={(e) => e.stopPropagation()}
        onClick={(e) => {
          e.stopPropagation();
          snapTo(0);
          onDelete(track);
        }}
        title={deleteTitle}
        aria-label={deleteTitle}
        className="absolute inset-y-0 right-0 w-20 flex items-center justify-center bg-red-500/90 hover:bg-red-500 active:bg-red-600 cursor-pointer transition-colors"
      >
        <Trash2 className="w-5 h-5 text-white" />
      </button>

      <motion.div
        drag="x"
        dragConstraints={{ left: REVEAL, right: 0 }}
        dragElastic={0}
        onDragStart={() => {
          dragging.current = true;
        }}
        onDragEnd={handleDragEnd}
        onClick={() => {
          if (dragging.current) return;
          if (xMV.get() < -10) {
            snapTo(0);
            return;
          }
          onPlay(track);
        }}
        style={{ x: xMV, touchAction: 'pan-y', backgroundColor: 'var(--color-surface)' }}
        className={cn(
          'relative z-10 flex items-center p-3.5 gap-3.5 cursor-pointer transition-colors duration-300',
          isActive ? 'active-glass' : 'glass hover:bg-white/5',
        )}
      >
        <div className="w-11 h-11 flex-shrink-0 relative">
          {track.coverUrl && !imgErr ? (
            <>
              {!imgLoaded && (
                <div className="w-11 h-11 rounded-lg bg-gradient-to-br from-primary-container/50 to-secondary-container/50 flex items-center justify-center">
                  <span className="text-base">🎵</span>
                </div>
              )}
              <img
                src={track.coverUrl}
                alt={track.title}
                className={imgLoaded ? 'w-11 h-11 rounded-lg object-cover' : 'hidden'}
                onLoad={() => setImgLoaded(true)}
                onError={() => setImgErr(true)}
              />
            </>
          ) : (
            <div className="w-11 h-11 rounded-lg bg-gradient-to-br from-primary-container/50 to-secondary-container/50 flex items-center justify-center">
              <span className="text-base">🎵</span>
            </div>
          )}
          {isActive && (
            <div className="absolute inset-0 rounded-lg bg-black/50 flex items-center justify-center">
              <BarChart3 className={cn('w-5 h-5 text-primary', isPlaying && 'animate-pulse')} />
            </div>
          )}
        </div>

        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-1.5 min-w-0">
            <h3 className={cn('text-sm font-semibold truncate', isActive ? 'text-primary' : 'text-on-surface')}>
              {track.title}
            </h3>
            {track.isFavorite && (
              <Heart className="w-3.5 h-3.5 text-tertiary fill-current shrink-0" />
            )}
          </div>
          <p className="text-xs text-on-surface-variant truncate mt-0.5">{track.artist}</p>
        </div>

        <span className="flex-shrink-0 text-xs text-on-surface-variant tabular-nums">{track.duration}</span>

        <div className="flex items-center gap-0.5 shrink-0">
          <button
            type="button"
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              onDelete(track);
            }}
            title={deleteTitle}
            aria-label={deleteTitle}
            className="hidden [@media(hover:hover)_and_(pointer:fine)]:flex w-8 h-8 rounded-full items-center justify-center text-on-surface-variant opacity-0 group-hover:opacity-100 focus-visible:opacity-100 hover:text-red-400 hover:bg-red-500/15 active:scale-90 transition-all cursor-pointer shrink-0"
          >
            <Trash2 className="w-4 h-4" />
          </button>

          <button
            type="button"
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              onAddToPlaylist(track);
            }}
            title="В плейлист"
            aria-label="В плейлист"
            className="w-8 h-8 rounded-full flex items-center justify-center text-on-surface-variant hover:text-primary hover:bg-white/10 active:scale-90 transition-all cursor-pointer shrink-0"
          >
            <ListPlus className="w-4 h-4" />
          </button>
        </div>
      </motion.div>
    </div>
  );
});
