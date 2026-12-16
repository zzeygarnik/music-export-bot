import { Heart, Library, ListMusic } from 'lucide-react';
import type { TabId } from '../types';
import { cn, hapticImpact } from '../lib/utils';

interface BottomNavProps {
  activeTab: TabId;
  onTabChange: (tab: TabId) => void;
  favoritesCount?: number;
}

const TABS: { id: TabId; label: string; icon: typeof Library }[] = [
  { id: 'library', label: 'Библиотека', icon: Library },
  { id: 'favorites', label: 'Избранное', icon: Heart },
  { id: 'playlists', label: 'Плейлисты', icon: ListMusic },
];

export function BottomNav({ activeTab, onTabChange, favoritesCount = 0 }: BottomNavProps) {
  return (
    <nav className="fixed bottom-0 left-0 w-full z-50 flex justify-around items-center px-4 h-20 bg-surface-dim/85 backdrop-blur-2xl border-t border-white/5">
      {TABS.map((tab) => {
        const active = activeTab === tab.id;
        const Icon = tab.icon;
        return (
          <button
            key={tab.id}
            onClick={() => {
              if (!active) hapticImpact('light');
              onTabChange(tab.id);
            }}
            className={cn(
              'relative flex flex-col items-center justify-center gap-1 min-w-[76px] py-1 transition-all duration-300',
              active ? 'text-primary' : 'text-on-surface-variant hover:text-white',
            )}
          >
            <div className="relative">
              <Icon className={cn('w-6 h-6', active && 'fill-primary/20')} />
              {tab.id === 'favorites' && favoritesCount > 0 && (
                <span className="absolute -top-1.5 -right-2.5 px-1 min-w-[16px] h-4 rounded-full bg-primary/25 text-primary text-[9px] font-bold flex items-center justify-center">
                  {favoritesCount > 99 ? '99+' : favoritesCount}
                </span>
              )}
            </div>
            <span className="text-[10px] font-medium tracking-wide font-sans">{tab.label}</span>
            {active && <span className="w-1 h-1 rounded-full bg-primary mt-0.5" />}
          </button>
        );
      })}
    </nav>
  );
}
