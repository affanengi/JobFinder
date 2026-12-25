import React, { useRef, useEffect } from 'react';
import { Sparkles, Calendar, Mail, FileCheck } from 'lucide-react';
import { AssistantMessage } from './types';
import { ChatMessageItem } from './ChatMessageItem';

interface ChatConversationProps {
  messages: AssistantMessage[];
  isWaiting?: boolean;
  streamStatus?: string | null;
  onSelectPrompt: (prompt: string) => void;
  onApproveAction: (actionId: string, ticket: string) => void;
  onRejectAction: (actionId: string) => void;
  onRetryAction?: (actionId: string) => void;
  onUpdateActionParameters?: (actionId: string, updatedParams: Record<string, any>) => void;
  isProcessingAction?: boolean;
}

export const ChatConversation: React.FC<ChatConversationProps> = ({
  messages,
  isWaiting = false,
  streamStatus = null,
  onSelectPrompt,
  onApproveAction,
  onRejectAction,
  onRetryAction,
  onUpdateActionParameters,
  isProcessingAction,
}) => {
  const scrollRef = useRef<HTMLDivElement>(null);

  // Auto-scroll to bottom on new message or waiting state
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, isWaiting]);

  const welcomePrompts = [
    {
      icon: <Calendar className="w-3.5 h-3.5 text-blue-400" />,
      title: 'Upcoming Schedule',
      prompt: 'What interviews do I have scheduled this week?',
    },
    {
      icon: <Mail className="w-3.5 h-3.5 text-amber-400" />,
      title: 'Outreach Follow-Up',
      prompt: 'Draft a follow-up email to the Stripe recruiter.',
    },
    {
      icon: <FileCheck className="w-3.5 h-3.5 text-emerald-400" />,
      title: 'Resume Alignment',
      prompt: 'Check my resume skills against the active Senior Backend role.',
    },
  ];

  return (
    <div
      ref={scrollRef}
      className="flex-1 overflow-y-auto px-4 py-3 space-y-2 bg-[#0D0D0D] scroll-smooth"
    >
      {messages.length === 0 ? (
        <div className="h-full flex flex-col justify-center items-center text-center py-8 px-2 space-y-4">
          <div className="w-12 h-12 rounded-2xl bg-gradient-to-br from-emerald-400/20 to-emerald-600/10 border border-emerald-500/30 flex items-center justify-center shadow-lg shadow-emerald-500/10">
            <Sparkles className="w-6 h-6 text-emerald-400" />
          </div>

          <div className="space-y-1">
            <h3 className="text-sm font-bold text-white tracking-tight">How can I help you today?</h3>
            <p className="text-xs text-neutral-400 max-w-xs leading-relaxed">
              Ask questions about your job search, draft recruiter follow-ups, or check and schedule interview slots.
            </p>
          </div>

          <div className="w-full max-w-sm space-y-2 pt-2">
            <span className="text-[10px] uppercase font-bold text-neutral-500 tracking-wider block text-left px-1">
              Suggested Actions:
            </span>
            {welcomePrompts.map((item, idx) => (
              <button
                key={idx}
                type="button"
                onClick={() => onSelectPrompt(item.prompt)}
                className="w-full flex items-center gap-2.5 p-2.5 rounded-xl bg-[#161616] hover:bg-[#1F1F1F] border border-white/10 hover:border-white/20 text-left transition-all group cursor-pointer"
              >
                <div className="p-1.5 rounded-lg bg-black/40 border border-white/10">
                  {item.icon}
                </div>
                <div className="min-w-0 flex-1">
                  <div className="text-[11px] font-semibold text-white group-hover:text-emerald-400 transition-colors">
                    {item.title}
                  </div>
                  <div className="text-[10px] text-neutral-400 truncate">{item.prompt}</div>
                </div>
              </button>
            ))}
          </div>
        </div>
      ) : (
        messages.map((msg) => (
          <ChatMessageItem
            key={msg.id}
            message={msg}
            onApproveAction={onApproveAction}
            onRejectAction={onRejectAction}
            onRetryAction={onRetryAction}
            onUpdateActionParameters={onUpdateActionParameters}
            isProcessingAction={isProcessingAction}
          />
        ))
      )}

      {/* Thinking / Live Stream Status Pill */}
      {isWaiting && (
        <div className="flex items-start gap-2 my-2.5" data-testid="assistant-stream-status">
          <div className="p-1.5 rounded-lg bg-white/5 border border-white/10">
            <Sparkles className="w-3.5 h-3.5 text-emerald-400 animate-pulse" />
          </div>
          <div className="p-3 rounded-2xl rounded-tl-sm bg-[#1F1F1F] border border-white/10 flex items-center gap-1.5">
            <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-bounce" style={{ animationDelay: '0ms' }} />
            <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-bounce" style={{ animationDelay: '150ms' }} />
            <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-bounce" style={{ animationDelay: '300ms' }} />
            <span className="text-[11px] text-neutral-400 ml-2 font-mono">
              {streamStatus || 'Thinking & analyzing profile...'}
            </span>
          </div>
        </div>
      )}
    </div>
  );
};
