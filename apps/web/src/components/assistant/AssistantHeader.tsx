import React from 'react';
import { Sparkles, GripHorizontal, ChevronDown, X, Trash2, Menu, Plus } from 'lucide-react';

interface AssistantHeaderProps {
  onMinimize: () => void;
  onClose: () => void;
  onNewChat?: () => void;
  onToggleHistory?: () => void;
  isHistoryOpen?: boolean;
  onClearHistory?: () => void;
  dragHandleProps?: Record<string, any>;
  isDragging?: boolean;
}

export const AssistantHeader: React.FC<AssistantHeaderProps> = ({
  onMinimize,
  onClose,
  onNewChat,
  onToggleHistory,
  isHistoryOpen = false,
  onClearHistory,
  dragHandleProps = {},
  isDragging = false,
}) => {
  return (
    <div
      className={`h-12 border-b border-white/10 bg-[#161616] px-3 flex items-center justify-between select-none shrink-0 ${
        isDragging ? 'cursor-grabbing' : ''
      }`}
    >
      {/* Title, Drag Handle & Hamburger Menu */}
      <div className="flex items-center gap-1.5 min-w-0 flex-1">
        {/* Dedicated Drag Handle */}
        <div
          {...dragHandleProps}
          className="p-1 rounded text-neutral-400 hover:text-white hover:bg-white/5 cursor-grab active:cursor-grabbing transition-colors"
          title="Click and drag to reposition assistant"
          aria-label="Reposition chat window"
        >
          <GripHorizontal className="w-4 h-4" />
        </div>

        {/* Hamburger Menu ("three lines" / Chat History) */}
        {onToggleHistory && (
          <button
            type="button"
            onClick={onToggleHistory}
            className={`p-1.5 rounded-lg transition-colors cursor-pointer ${
              isHistoryOpen
                ? 'bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-500/40'
                : 'text-neutral-400 hover:text-white hover:bg-white/5'
            }`}
            title="Chat History"
            aria-label="Chat History"
            aria-expanded={isHistoryOpen}
          >
            <Menu className="w-4 h-4" />
          </button>
        )}

        {/* App Title */}
        <div className="flex items-center gap-1.5 min-w-0">
          <Sparkles className="w-4 h-4 text-emerald-400 shrink-0" />
          <span className="font-bold text-xs text-white tracking-tight truncate">JobFinder AI</span>
          <span className="hidden sm:inline-block text-[10px] font-mono px-1.5 py-0.2 rounded bg-emerald-500/10 text-emerald-300 border border-emerald-500/20">
            Copilot
          </span>
        </div>
      </div>

      {/* Header Actions */}
      <div className="flex items-center gap-1.5 shrink-0">
        {/* "+ New Chat" Button */}
        {onNewChat && (
          <button
            type="button"
            onClick={onNewChat}
            className="flex items-center gap-1 px-2 py-1 rounded-md text-[11px] font-medium text-emerald-300 bg-emerald-500/10 border border-emerald-500/20 hover:bg-emerald-500/20 hover:text-emerald-200 transition-colors cursor-pointer"
            title="Start New Chat"
            aria-label="Start New Chat"
          >
            <Plus className="w-3.5 h-3.5" />
            <span className="hidden xs:inline">New Chat</span>
          </button>
        )}

        {onClearHistory && (
          <button
            type="button"
            onClick={onClearHistory}
            className="p-1.5 rounded-lg text-neutral-400 hover:text-rose-400 hover:bg-rose-500/10 transition-colors cursor-pointer"
            title="Clear conversation"
            aria-label="Clear conversation"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </button>
        )}

        {/* Control B: Downward-Chevron Minimize Button */}
        <button
          type="button"
          onClick={onMinimize}
          className="p-1.5 rounded-lg text-neutral-400 hover:text-white hover:bg-white/5 transition-colors cursor-pointer"
          title="Minimize to floating bar"
          aria-label="Minimize assistant"
        >
          <ChevronDown className="w-4 h-4" />
        </button>

        {/* Control C: Close Button */}
        <button
          type="button"
          onClick={onClose}
          className="p-1.5 rounded-lg text-neutral-400 hover:text-rose-400 hover:bg-rose-500/10 transition-colors cursor-pointer"
          title="Close assistant (Esc)"
          aria-label="Close assistant"
        >
          <X className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
};
