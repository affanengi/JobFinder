import React from 'react';
import { Sparkles, ChevronUp, Loader2 } from 'lucide-react';

interface MinimizedAssistantBarProps {
  onRestore: () => void;
  isExecuting?: boolean;
  activeStagedCount?: number;
}

export const MinimizedAssistantBar: React.FC<MinimizedAssistantBarProps> = ({
  onRestore,
  isExecuting = false,
  activeStagedCount = 0,
}) => {
  return (
    <div
      onClick={onRestore}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onRestore();
        }
      }}
      className="fixed bottom-6 right-6 z-40 bg-[#161616] border border-white/20 hover:border-white/40 shadow-2xl px-4 py-2 rounded-full flex items-center gap-2.5 cursor-pointer group transition-all transform hover:-translate-y-0.5 active:translate-y-0 select-none animate-in fade-in duration-200"
      title="Click to restore JobFinder AI window (Cmd+J)"
      aria-label="Restore JobFinder AI assistant window"
    >
      <div className="relative flex items-center justify-center">
        <Sparkles className="w-4 h-4 text-emerald-400 group-hover:scale-110 transition-transform" />
        {isExecuting && (
          <span className="absolute -top-1 -right-1 flex h-2 w-2">
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
            <span className="relative inline-flex rounded-full h-2 w-2 bg-blue-500" />
          </span>
        )}
      </div>

      <span className="text-xs font-bold text-white tracking-tight">JobFinder AI</span>

      {isExecuting && (
        <span className="flex items-center gap-1 text-[10px] font-mono text-blue-400 bg-blue-500/10 px-1.5 py-0.5 rounded border border-blue-500/20">
          <Loader2 className="w-2.5 h-2.5 animate-spin" />
          <span>Active</span>
        </span>
      )}

      {activeStagedCount > 0 && !isExecuting && (
        <span className="text-[10px] font-mono text-amber-400 bg-amber-500/10 px-1.5 py-0.5 rounded border border-amber-500/20">
          Action Staged
        </span>
      )}

      <div className="p-0.5 rounded-full bg-white/5 text-neutral-400 group-hover:text-white transition-colors">
        <ChevronUp className="w-3.5 h-3.5" />
      </div>
    </div>
  );
};
