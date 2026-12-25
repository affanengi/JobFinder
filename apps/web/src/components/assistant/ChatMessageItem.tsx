import React from 'react';
import { Sparkles, User } from 'lucide-react';
import { AssistantMessage } from './types';
import { MarkdownRenderer } from './MarkdownRenderer';
import { ToolExecutionPill } from './ToolExecutionPill';
import { StagedActionCard } from './StagedActionCard';

interface ChatMessageItemProps {
  message: AssistantMessage;
  onApproveAction: (actionId: string, ticket: string) => void;
  onRejectAction: (actionId: string) => void;
  onRetryAction?: (actionId: string) => void;
  onUpdateActionParameters?: (actionId: string, updatedParams: Record<string, any>) => void;
  isProcessingAction?: boolean;
}

export const ChatMessageItem: React.FC<ChatMessageItemProps> = React.memo(({
  message,
  onApproveAction,
  onRejectAction,
  onRetryAction,
  onUpdateActionParameters,
  isProcessingAction,
}) => {
  const isUser = message.sender === 'user';
  const isSystem = message.sender === 'system';

  if (isSystem) {
    return (
      <div className="flex justify-center my-2">
        <div className="px-3 py-1 rounded-full bg-white/5 border border-white/10 text-[10px] text-neutral-400">
          {message.content}
        </div>
      </div>
    );
  }

  return (
    <div className={`flex flex-col my-2.5 ${isUser ? 'items-end' : 'items-start'}`}>
      {/* Sender indicator header */}
      <div className={`flex items-center gap-1.5 mb-1 px-1 text-[10px] text-neutral-400 ${isUser ? 'flex-row-reverse' : ''}`}>
        {isUser ? (
          <>
            <User className="w-3 h-3 text-emerald-400" />
            <span>You</span>
          </>
        ) : (
          <>
            <Sparkles className="w-3 h-3 text-emerald-400" />
            <span className="font-semibold text-white">JobFinder AI</span>
          </>
        )}
        <span className="text-neutral-500 text-[9px]">{message.timestamp}</span>
      </div>

      {/* Tool execution badge (if any) */}
      {!isUser && message.toolActivity && (
        <ToolExecutionPill activity={message.toolActivity} />
      )}

      {/* Message Bubble */}
      <div
        className={`max-w-[88%] text-xs leading-relaxed transition-all ${
          isUser
            ? 'bg-white/10 text-white border border-white/15 rounded-2xl rounded-tr-sm px-4 py-2.5 shadow-sm'
            : 'bg-[#1F1F1F] text-neutral-200 border border-white/10 rounded-2xl rounded-tl-sm px-4 py-3 shadow-sm'
        }`}
      >
        <MarkdownRenderer content={message.content} />
      </div>

      {/* Staged Action Card (if any attached to this message) */}
      {!isUser && message.stagedAction && (
        <div className="w-full max-w-[95%]">
          <StagedActionCard
            action={message.stagedAction}
            onApprove={onApproveAction}
            onReject={onRejectAction}
            onRetry={onRetryAction}
            onUpdateParameters={onUpdateActionParameters}
            isProcessing={isProcessingAction}
          />
        </div>
      )}
    </div>
  );
});
