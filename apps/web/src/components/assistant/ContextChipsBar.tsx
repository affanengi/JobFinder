import React from 'react';
import { X, Briefcase, User, MapPin, FileEdit, HelpCircle } from 'lucide-react';
import { ViewportContextChip } from './types';

interface ContextChipsBarProps {
  chips: ViewportContextChip[];
  onDismissChip: (id: string) => void;
  onClearAll: () => void;
}

export const ContextChipsBar: React.FC<ContextChipsBarProps> = ({ chips, onDismissChip, onClearAll }) => {
  if (chips.length === 0) return null;

  const getIcon = (type: ViewportContextChip['type']) => {
    switch (type) {
      case 'APPLICATION':
        return <Briefcase className="w-3 h-3 text-emerald-400 shrink-0" />;
      case 'CONTACT':
        return <User className="w-3 h-3 text-blue-400 shrink-0" />;
      case 'ROUTE':
        return <MapPin className="w-3 h-3 text-purple-400 shrink-0" />;
      case 'FORM':
        return <FileEdit className="w-3 h-3 text-amber-400 shrink-0" />;
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-1.5 px-3 py-1.5 border-b border-white/10 bg-[#121212] shrink-0">
      <span className="text-[10px] uppercase font-bold text-neutral-400 tracking-wider flex items-center gap-1">
        <span>Context:</span>
        <span
          className="cursor-help text-neutral-500 hover:text-neutral-300"
          title="Active page context shared with the assistant. Dismiss any chip you wish to exclude."
        >
          <HelpCircle className="w-2.5 h-2.5" />
        </span>
      </span>

      {chips.map((chip) => (
        <div
          key={chip.id}
          className="flex items-center gap-1 px-2 py-0.5 rounded-md bg-[#1F1F1F] border border-white/15 text-[11px] text-white transition-colors hover:border-white/30"
        >
          {getIcon(chip.type)}
          <span className="truncate max-w-[140px] font-medium">{chip.label}</span>
          <button
            type="button"
            onClick={() => onDismissChip(chip.id)}
            className="text-neutral-400 hover:text-rose-400 transition-colors p-0.5 -mr-0.5 rounded cursor-pointer"
            aria-label={`Remove context for ${chip.label}`}
          >
            <X className="w-3 h-3" />
          </button>
        </div>
      ))}

      {chips.length > 1 && (
        <button
          type="button"
          onClick={onClearAll}
          className="text-[10px] text-neutral-400 hover:text-rose-400 underline ml-auto transition-colors cursor-pointer"
        >
          Clear all
        </button>
      )}
    </div>
  );
};
