import React, { useState, useRef, useEffect } from 'react';
import { Send, Loader2, Sparkles, Square } from 'lucide-react';

interface ComposerInputProps {
  onSendMessage: (text: string) => void;
  isWaiting?: boolean;
  onSelectPrompt?: (prompt: string) => void;
  onStop?: () => void;
}

export const ComposerInput: React.FC<ComposerInputProps> = ({
  onSendMessage,
  isWaiting = false,
  onSelectPrompt,
  onStop,
}) => {
  const [text, setText] = useState('');
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // Auto-resize textarea height
  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 120)}px`;
    }
  }, [text]);

  const handleSend = () => {
    const trimmed = text.trim();
    if (!trimmed || isWaiting) return;
    onSendMessage(trimmed);
    setText('');
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter') {
      if (e.shiftKey) {
        // Allow newline
        return;
      }
      e.preventDefault();
      handleSend();
    }
  };

  const quickPills = [
    'What interviews do I have this week?',
    'Draft a follow-up email to recruiter',
    'Review my resume match for this role',
  ];

  return (
    <div className="border-t border-white/10 bg-[#141414] p-3 space-y-2 shrink-0">
      {/* Quick Action Suggestion Chips */}
      {onSelectPrompt && (
        <div className="flex items-center gap-1.5 overflow-x-auto pb-1 scrollbar-none">
          {quickPills.map((pill, i) => (
            <button
              key={i}
              type="button"
              onClick={() => onSelectPrompt(pill)}
              className="text-[10px] whitespace-nowrap px-2.5 py-1 rounded-full bg-[#1F1F1F] hover:bg-[#282828] border border-white/10 text-neutral-300 hover:text-white transition-all cursor-pointer shrink-0"
            >
              {pill}
            </button>
          ))}
        </div>
      )}

      {/* Textarea & Send Button */}
      <div className="relative flex items-end gap-2 bg-[#1F1F1F] border border-white/20 rounded-xl px-3 py-2 focus-within:border-emerald-500/80 transition-colors">
        <textarea
          ref={textareaRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask JobFinder AI anything... (Enter to send)"
          rows={1}
          disabled={isWaiting}
          className="flex-1 bg-transparent text-xs text-white placeholder-neutral-500 focus:outline-none resize-none max-h-32 leading-relaxed"
          style={{ minHeight: '24px' }}
        />

        <div className="flex items-center gap-1 shrink-0 pb-0.5">
          {isWaiting && onStop && (
            <button
              type="button"
              onClick={onStop}
              className="p-1.5 rounded-lg bg-rose-500/20 text-rose-300 border border-rose-500/30 hover:bg-rose-500/30 transition-all cursor-pointer shadow-sm"
              title="Stop generating"
              aria-label="Stop generating"
            >
              <Square className="w-3.5 h-3.5 fill-current" />
            </button>
          )}
          <button
            type="button"
            onClick={handleSend}
            disabled={!text.trim() || isWaiting}
            className="p-1.5 rounded-lg bg-white text-black hover:bg-neutral-200 disabled:opacity-30 disabled:hover:bg-white transition-all cursor-pointer disabled:cursor-not-allowed shadow-sm"
            title="Send message (Enter)"
            aria-label="Send message"
          >
            {isWaiting ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Send className="w-3.5 h-3.5" />
            )}
          </button>
        </div>
      </div>

      <div className="flex items-center justify-between text-[10px] text-neutral-500 px-1">
        <span className="flex items-center gap-1">
          <Sparkles className="w-2.5 h-2.5 text-emerald-400" />
          <span>JobFinder Copilot · Master Profile Grounded</span>
        </span>
        <span>Shift+Enter for newline</span>
      </div>
    </div>
  );
};
