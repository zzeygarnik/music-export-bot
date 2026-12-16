export type TrackSource = 'SC' | 'YouTube' | 'YT Music' | 'Spotify' | 'YM' | 'VK' | 'Upload';

export interface Track {
  id: string;
  title: string;
  artist: string;
  duration: string;
  durationSec: number;
  coverUrl: string;
  source: TrackSource;
  isFavorite: boolean;
}

export interface Playlist {
  id: number;
  name: string;
  createdAt: string | null;
  fileIds: string[];
  trackCount: number;
}

export type RepeatMode = 0 | 1 | 2 | 3 | 'inf';

export type TabId = 'library' | 'favorites' | 'playlists';

export interface TelegramBackButton {
  isVisible: boolean;
  show: () => void;
  hide: () => void;
  onClick: (cb: () => void) => void;
  offClick: (cb: () => void) => void;
}

export interface TelegramHapticFeedback {
  impactOccurred: (style: 'light' | 'medium' | 'heavy' | 'rigid' | 'soft') => void;
  notificationOccurred: (type: 'error' | 'success' | 'warning') => void;
  selectionChanged: () => void;
}

export interface TelegramWebApp {
  initData: string;
  viewportHeight?: number;
  viewportStableHeight?: number;
  ready: () => void;
  expand: () => void;
  close: () => void;
  openLink?: (url: string, options?: { try_instant_view?: boolean }) => void;
  sendData?: (data: string) => void;
  onEvent?: (eventType: string, cb: (...args: unknown[]) => void) => void;
  offEvent?: (eventType: string, cb: (...args: unknown[]) => void) => void;
  showConfirm?: (message: string, cb: (confirmed: boolean) => void) => void;
  BackButton?: TelegramBackButton;
  HapticFeedback?: TelegramHapticFeedback;
}

export interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>;
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed'; platform: string }>;
}

declare global {
  interface Window {
    Telegram?: {
      WebApp?: TelegramWebApp;
    };
  }
}
