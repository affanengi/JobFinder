import React, { useRef, useState, useEffect, useCallback } from 'react';
import { AssistantHeader } from './AssistantHeader';
import { ChatConversation } from './ChatConversation';
import { ComposerInput } from './ComposerInput';
import { MinimizedAssistantBar } from './MinimizedAssistantBar';
import { useViewportContext } from './hooks/useViewportContext';
import { useAssistantChat } from './hooks/useAssistantChat';
import { MessageSquare, Trash2, Plus, RefreshCw, X } from 'lucide-react';

type AssistantChatState = Omit<ReturnType<typeof useAssistantChat>, 'streamStatus' | 'stopGeneration'> & {
  streamStatus?: string | null;
  stopGeneration?: () => void;
};

interface FloatingAssistantWindowProps {
  chatState?: AssistantChatState;
}

function formatConversationDate(isoString: string): string {
  if (!isoString) return '';
  try {
    const date = new Date(isoString);
    const now = new Date();
    const isToday =
      date.getDate() === now.getDate() &&
      date.getMonth() === now.getMonth() &&
      date.getFullYear() === now.getFullYear();

    if (isToday) {
      return `Today ${date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    }
    return date.toLocaleDateString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

export const FloatingAssistantWindow: React.FC<FloatingAssistantWindowProps> = ({ chatState }) => {
  const internalChatState = useAssistantChat();
  const state = chatState || internalChatState;

  const { chips } = useViewportContext();

  const windowRef = useRef<HTMLDivElement>(null);
  const [isDragging, setIsDragging] = useState(false);
  const dragRef = useRef<{ isDragging: boolean; mouseX: number; mouseY: number; startX: number; startY: number }>({
    isDragging: false,
    mouseX: 0,
    mouseY: 0,
    startX: 0,
    startY: 0,
  });

  const windowWidth = 440;
  const windowHeight = 600;
  const { position, updatePosition } = state;

  // Window position bounded to viewport
  const clampPosition = useCallback(
    (x: number, y: number) => {
      if (typeof window === 'undefined') return { x, y };
      const padding = 16;
      const maxX = Math.max(padding, (window.innerWidth || 1024) - windowWidth - padding);
      const maxY = Math.max(padding, (window.innerHeight || 768) - windowHeight - padding);
      return {
        x: Math.min(Math.max(padding, x), maxX),
        y: Math.min(Math.max(padding, y), maxY),
      };
    },
    [windowWidth, windowHeight]
  );

  // Recalculate position on window resize (depends only on stable position/updatePosition, not chat state)
  useEffect(() => {
    const handleResize = () => {
      updatePosition(clampPosition(position.x, position.y));
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, [clampPosition, position.x, position.y, updatePosition]);

  // Window pointermove and pointerup listeners when dragging
  useEffect(() => {
    if (!isDragging) return;

    const onPointerMove = (e: PointerEvent) => {
      if (!dragRef.current.isDragging) return;
      const clientX = e.clientX ?? 0;
      const clientY = e.clientY ?? 0;
      const dx = clientX - dragRef.current.mouseX;
      const dy = clientY - dragRef.current.mouseY;
      const nextPos = clampPosition(dragRef.current.startX + dx, dragRef.current.startY + dy);
      updatePosition(nextPos);
    };

    const onPointerUp = () => {
      dragRef.current.isDragging = false;
      setIsDragging(false);
    };

    window.addEventListener('pointermove', onPointerMove);
    window.addEventListener('pointerup', onPointerUp);
    return () => {
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerup', onPointerUp);
    };
  }, [isDragging, clampPosition, updatePosition]);

  // Pointer drag start handler for Header Drag Handle
  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    const clientX = e.clientX ?? (e.nativeEvent as any)?.clientX ?? 0;
    const clientY = e.clientY ?? (e.nativeEvent as any)?.clientY ?? 0;
    const button = e.button ?? (e.nativeEvent as any)?.button ?? 0;
    if (button !== 0) return;
    dragRef.current = {
      isDragging: true,
      mouseX: clientX,
      mouseY: clientY,
      startX: state.position.x,
      startY: state.position.y,
    };
    setIsDragging(true);
  };

  // If minimized, render only the collapsed floating pill
  if (state.isOpen && state.isMinimized) {
    return (
      <MinimizedAssistantBar
        onRestore={state.restore}
        isExecuting={state.isProcessingAction || state.isWaiting}
        activeStagedCount={state.activeStagedCount}
      />
    );
  }

  // If closed, render nothing
  if (!state.isOpen) {
    return null;
  }

  const dragHandleProps = {
    onPointerDown: handlePointerDown,
  };

  return (
    <div
      ref={windowRef}
      role="dialog"
      aria-label="JobFinder AI Floating Copilot"
      aria-modal="false"
      style={{
        left: `${state.position.x}px`,
        top: `${state.position.y}px`,
        width: `${windowWidth}px`,
        height: `${windowHeight}px`,
      }}
      className={`fixed z-40 bg-[#161616] border border-white/15 rounded-2xl shadow-2xl flex flex-col overflow-hidden animate-in fade-in zoom-in-95 duration-150 select-text ${
        isDragging ? 'ring-1 ring-emerald-500/40 select-none' : ''
      }`}
    >
      {/* 1. Window Header with Drag Handle, Hamburger History Menu, New Chat, Minimize & Close Controls */}
      <AssistantHeader
        onMinimize={state.minimize}
        onClose={state.close}
        onNewChat={state.startNewChat}
        onToggleHistory={state.toggleHistory}
        isHistoryOpen={state.isHistoryOpen}
        onClearHistory={state.clearHistory}
        dragHandleProps={dragHandleProps}
        isDragging={isDragging}
      />

      {/* 2. Chat Area OR Conversation History Panel */}
      {state.isHistoryOpen ? (
        <div className="flex-1 flex flex-col overflow-hidden bg-[#141414] animate-in fade-in duration-150">
          {/* History Subheader */}
          <div className="px-4 py-2.5 border-b border-white/10 flex items-center justify-between bg-[#181818]">
            <div className="flex items-center gap-2">
              <MessageSquare className="w-4 h-4 text-emerald-400" />
              <span className="text-xs font-semibold text-white tracking-tight">Recent Conversations</span>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={state.startNewChat}
                className="flex items-center gap-1 px-2 py-1 rounded text-[11px] font-medium text-emerald-300 bg-emerald-500/10 border border-emerald-500/20 hover:bg-emerald-500/20 transition-colors cursor-pointer"
                title="Start a new chat"
              >
                <Plus className="w-3 h-3" />
                <span>New</span>
              </button>
              <button
                type="button"
                onClick={state.toggleHistory}
                className="p-1 rounded text-neutral-400 hover:text-white hover:bg-white/10 transition-colors cursor-pointer"
                title="Back to conversation"
                aria-label="Close conversation history"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          {/* History List */}
          <div className="flex-1 overflow-y-auto divide-y divide-white/5 p-2 space-y-1">
            {state.isLoadingHistory ? (
              <div className="py-16 text-center text-xs text-neutral-400">
                <RefreshCw className="w-4 h-4 animate-spin text-emerald-400 mx-auto mb-2" />
                Loading conversations...
              </div>
            ) : !state.conversations || state.conversations.length === 0 ? (
              <div className="py-16 text-center px-4">
                <MessageSquare className="w-8 h-8 text-neutral-600 mx-auto mb-2 opacity-60" />
                <p className="text-xs font-medium text-neutral-300">No past conversations yet</p>
                <p className="text-[11px] text-neutral-500 mt-1">Your chat history will be automatically stored here.</p>
                <button
                  type="button"
                  onClick={state.startNewChat}
                  className="mt-4 px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-500/10 border border-emerald-500/20 text-emerald-300 hover:bg-emerald-500/20 transition-colors cursor-pointer"
                >
                  Start New Chat
                </button>
              </div>
            ) : (
              state.conversations.map((conv) => {
                const isActive = conv.conversationId === state.conversationId;
                return (
                  <div
                    key={conv.conversationId}
                    onClick={() => state.loadConversation(conv.conversationId)}
                    className={`p-2.5 rounded-xl transition-all cursor-pointer group flex items-start justify-between gap-2 border ${
                      isActive
                        ? 'bg-emerald-500/10 border-emerald-500/30'
                        : 'bg-[#1A1A1A]/60 border-transparent hover:bg-[#202020] hover:border-white/10'
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5 mb-1">
                        <span className="text-xs font-medium text-white truncate group-hover:text-emerald-300 transition-colors">
                          {conv.title || 'Conversation'}
                        </span>
                        {isActive && (
                          <span className="px-1.5 py-0.2 rounded font-mono text-[9px] bg-emerald-500/20 text-emerald-300 border border-emerald-500/30">
                            Active
                          </span>
                        )}
                      </div>
                      {conv.lastMessage && (
                        <p className="text-[11px] text-neutral-400 line-clamp-1 truncate mb-1">
                          {conv.lastMessage}
                        </p>
                      )}
                      <div className="flex items-center gap-2 text-[10px] text-neutral-500 font-mono">
                        <span>{formatConversationDate(conv.updatedAt)}</span>
                        {conv.messageCount > 0 && (
                          <span>• {conv.messageCount} msgs</span>
                        )}
                      </div>
                    </div>

                    {/* Delete Conversation Button */}
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        state.deleteConversation(conv.conversationId);
                      }}
                      className="p-1 rounded text-neutral-500 hover:text-rose-400 hover:bg-rose-500/10 transition-colors opacity-0 group-hover:opacity-100 cursor-pointer"
                      title="Delete conversation"
                      aria-label="Delete conversation"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                );
              })
            )}
          </div>
        </div>
      ) : (
        <>
          {/* 3. Conversation Message Scrollport */}
          <ChatConversation
            messages={state.messages}
            isWaiting={state.isWaiting}
            streamStatus={state.streamStatus}
            onSelectPrompt={(prompt) => state.sendMessage(prompt, chips)}
            onApproveAction={state.approveAction}
            onRejectAction={state.rejectAction}
            onRetryAction={state.retryAction}
            onUpdateActionParameters={state.updateActionParameters}
            isProcessingAction={state.isProcessingAction}
          />

          {/* 4. Composer Input */}
          <ComposerInput
            onSendMessage={(text) => state.sendMessage(text, chips)}
            isWaiting={state.isWaiting}
            onSelectPrompt={(prompt) => state.sendMessage(prompt, chips)}
            onStop={state.stopGeneration}
          />
        </>
      )}
    </div>
  );
};
