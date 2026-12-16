import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';
import type { TrackSource } from '../types';

export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

export function formatDuration(sec: number | null | undefined): string {
  if (!sec || !Number.isFinite(sec) || sec <= 0) return '--:--';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

export function formatTime(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) return '0:00';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

export function mapSource(src: string): TrackSource {
  const map: Record<string, TrackSource> = {
    sc: 'SC',
    yt: 'YouTube',
    ytm: 'YT Music',
    vk: 'VK',
    spotify: 'Spotify',
    ym: 'YM',
    upload: 'Upload',
    tag_editor: 'SC',
  };
  return map[src] ?? 'SC';
}

export function pluralTracks(n: number): string {
  const abs = Math.abs(n) % 100;
  const last = abs % 10;
  if (abs >= 11 && abs <= 19) return `${n} треков`;
  if (last === 1) return `${n} трек`;
  if (last >= 2 && last <= 4) return `${n} трека`;
  return `${n} треков`;
}

export function hapticImpact(style: 'light' | 'medium' | 'heavy' = 'light'): void {
  try {
    window.Telegram?.WebApp?.HapticFeedback?.impactOccurred(style);
  } catch {
    // ignore outside Telegram
  }
}

export function hapticNotify(type: 'success' | 'warning' | 'error'): void {
  try {
    window.Telegram?.WebApp?.HapticFeedback?.notificationOccurred(type);
  } catch {
    // ignore outside Telegram
  }
}
