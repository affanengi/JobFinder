import { useState, useEffect, useCallback, useRef } from 'react';
import {
  AssistantMessage,
  ConversationSummary,
  FloatingWindowCoordinates,
  ViewportContextChip,
} from '../types';
import { AssistantService } from '../../../services/assistantService';

const STORAGE_KEY_MESSAGES = 'jobfinder_assistant_messages_v1';
const STORAGE_KEY_POS = 'jobfinder_assistant_pos_v1';

const generateConversationId = () =>
  `conv_${Date.now()}_${Math.random().toString(36).substring(2, 8)}`;

export function useAssistantChat() {
  const [isOpen, setIsOpen] = useState(false);
  const [isMinimized, setIsMinimized] = useState(false);
  const [isWaiting, setIsWaiting] = useState(false);
  const [streamStatus, setStreamStatus] = useState<string | null>(null);
  const [isProcessingAction, setIsProcessingAction] = useState(false);
  const streamAbortRef = useRef<AbortController | null>(null);
  const storageTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const latestMessagesRef = useRef<AssistantMessage[]>([]);
  const actionExecutingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Active Conversation ID
  const [conversationId, setConversationId] = useState<string>(generateConversationId);

  // History Drawer State
  const [isHistoryOpen, setIsHistoryOpen] = useState(false);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [isLoadingHistory, setIsLoadingHistory] = useState(false);

  // Initial Window Coordinates (bottom-right default)
  const [position, setPosition] = useState<FloatingWindowCoordinates>(() => {
    try {
      const saved = sessionStorage.getItem(STORAGE_KEY_POS);
      if (saved) return JSON.parse(saved);
    } catch {
      // Fallback
    }
    const defaultX = typeof window !== 'undefined' ? Math.max(16, window.innerWidth - 440 - 24) : 100;
    const defaultY = typeof window !== 'undefined' ? Math.max(16, window.innerHeight - 600 - 24) : 100;
    return { x: defaultX, y: defaultY };
  });

  // Persistent Messages
  const [messages, setMessages] = useState<AssistantMessage[]>(() => {
    try {
      const saved = sessionStorage.getItem(STORAGE_KEY_MESSAGES);
      if (saved) return JSON.parse(saved);
    } catch {
      // Fallback
    }
    return [];
  });

  // Sync position to session storage
  const updatePosition = useCallback((newPos: FloatingWindowCoordinates) => {
    setPosition(newPos);
    try {
      sessionStorage.setItem(STORAGE_KEY_POS, JSON.stringify(newPos));
    } catch {
      // Storage unavailable
    }
  }, []);

  // Helper to immediately persist latest messages to sessionStorage
  const flushMessagesToStorage = useCallback((nextMessages?: AssistantMessage[]) => {
    if (storageTimerRef.current) {
      clearTimeout(storageTimerRef.current);
      storageTimerRef.current = null;
    }
    try {
      sessionStorage.setItem(STORAGE_KEY_MESSAGES, JSON.stringify(nextMessages ?? latestMessagesRef.current));
    } catch {
      // Storage unavailable
    }
  }, []);

  // Debounce messages sync to sessionStorage (300ms) so rapid streaming tokens do not run sync JSON.stringify
  useEffect(() => {
    latestMessagesRef.current = messages;
    if (storageTimerRef.current) {
      clearTimeout(storageTimerRef.current);
    }
    storageTimerRef.current = setTimeout(() => {
      storageTimerRef.current = null;
      try {
        sessionStorage.setItem(STORAGE_KEY_MESSAGES, JSON.stringify(messages));
      } catch {
        // Storage unavailable
      }
    }, 300);
    return () => {
      if (storageTimerRef.current) {
        clearTimeout(storageTimerRef.current);
        storageTimerRef.current = null;
      }
    };
  }, [messages]);

  // Stop active generation stream cleanly and flush persisted messages
  const stopGeneration = useCallback(() => {
    if (streamAbortRef.current) {
      streamAbortRef.current.abort();
      streamAbortRef.current = null;
    }
    setIsWaiting(false);
    setStreamStatus(null);
    flushMessagesToStorage();
  }, [flushMessagesToStorage]);

  // Global Keyboard Shortcut: Cmd+J / Ctrl+J
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'j') {
        e.preventDefault();
        setIsOpen((prev) => {
          if (!prev) {
            setIsMinimized(false);
            return true;
          } else if (isMinimized) {
            setIsMinimized(false);
            return true;
          } else {
            return false;
          }
        });
      } else if (e.key === 'Escape' && isOpen && !isMinimized) {
        // Esc aborts active stream and closes assistant
        stopGeneration();
        setIsOpen(false);
        setIsMinimized(false);
        setIsHistoryOpen(false);
        // Start fresh next time
        setConversationId(generateConversationId());
        setMessages([]);
        try {
          sessionStorage.removeItem(STORAGE_KEY_MESSAGES);
        } catch {}
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, isMinimized, stopGeneration]);

  // Abort any in-flight stream, clear optimistic action timer, and flush storage on unmount
  useEffect(() => {
    return () => {
      if (streamAbortRef.current) {
        streamAbortRef.current.abort();
        streamAbortRef.current = null;
      }
      if (actionExecutingTimerRef.current) {
        clearTimeout(actionExecutingTimerRef.current);
        actionExecutingTimerRef.current = null;
      }
      flushMessagesToStorage();
    };
  }, [flushMessagesToStorage]);

  // Toggle Open/Close
  const toggleOpen = useCallback(() => {
    setIsOpen((prev) => {
      if (!prev) {
        setIsMinimized(false);
        return true;
      }
      return false;
    });
  }, []);

  // Minimize Window
  const minimize = useCallback(() => {
    setIsMinimized(true);
  }, []);

  // Restore Window
  const restore = useCallback(() => {
    setIsMinimized(false);
    setIsOpen(true);
  }, []);

  // Close Window — Aborts active stream & resets active conversation for next open
  const close = useCallback(() => {
    stopGeneration();
    setIsOpen(false);
    setIsMinimized(false);
    setIsHistoryOpen(false);
    const newId = generateConversationId();
    setConversationId(newId);
    setMessages([]);
    try {
      sessionStorage.removeItem(STORAGE_KEY_MESSAGES);
    } catch {}
  }, [stopGeneration]);

  // Clear Messages
  const clearHistory = useCallback(() => {
    setMessages([]);
    try {
      sessionStorage.removeItem(STORAGE_KEY_MESSAGES);
    } catch {
      // Storage unavailable
    }
  }, []);

  // Start a Brand New Chat
  const startNewChat = useCallback(() => {
    const newId = generateConversationId();
    setConversationId(newId);
    setMessages([]);
    setIsHistoryOpen(false);
    try {
      sessionStorage.removeItem(STORAGE_KEY_MESSAGES);
    } catch {}
  }, []);

  // Toggle History Drawer
  const toggleHistory = useCallback(() => {
    setIsHistoryOpen((prev) => !prev);
  }, []);

  // Fetch Conversation History
  const refreshConversations = useCallback(async () => {
    setIsLoadingHistory(true);
    try {
      const list = await AssistantService.listConversations();
      setConversations(list);
    } catch (err) {
      console.warn('Error fetching conversation history:', err);
    } finally {
      setIsLoadingHistory(false);
    }
  }, []);

  // Fetch conversations when history drawer opens
  useEffect(() => {
    if (isHistoryOpen) {
      refreshConversations();
    }
  }, [isHistoryOpen, refreshConversations]);

  // Load a Past Conversation Session
  const loadConversation = useCallback(async (convId: string) => {
    setIsWaiting(true);
    try {
      const detail = await AssistantService.getConversationDetail(convId);
      if (detail && detail.messages && detail.messages.length > 0) {
        setConversationId(convId);
        const loaded: AssistantMessage[] = detail.messages.map((m, idx) => ({
          id: `loaded_${convId}_${idx}`,
          sender: m.role,
          content: m.content,
          timestamp: m.timestamp
            ? new Date(m.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
            : new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          toolActivity:
            m.toolCalls && m.toolCalls.length > 0
              ? {
                  toolName: m.toolCalls[m.toolCalls.length - 1].tool_name,
                  summary: m.toolCalls[m.toolCalls.length - 1].summary,
                  status: 'completed',
                }
              : undefined,
        }));
        setMessages(loaded);
      } else {
        setConversationId(convId);
        setMessages([]);
      }
      setIsHistoryOpen(false);
    } catch (err) {
      console.error('Error loading conversation:', err);
    } finally {
      setIsWaiting(false);
    }
  }, []);

  // Delete a Conversation
  const deleteConversation = useCallback(
    async (convId: string) => {
      await AssistantService.deleteConversation(convId);
      setConversations((prev) => prev.filter((c) => c.conversationId !== convId));
      if (convId === conversationId) {
        startNewChat();
      }
    },
    [conversationId, startNewChat]
  );

  // Send User Message via SSE Streaming with AbortController
  const sendMessage = useCallback(
    async (text: string, chips?: ViewportContextChip[] | string) => {
      // Cancel any previous in-flight stream
      if (streamAbortRef.current) {
        streamAbortRef.current.abort();
      }
      const abortController = new AbortController();
      streamAbortRef.current = abortController;

      const timestamp = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      const userMsg: AssistantMessage = {
        id: `msg_user_${Date.now()}`,
        sender: 'user',
        content: text,
        timestamp,
      };
      const assistantMsgId = `msg_assistant_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;

      setMessages((prev) => [...prev, userMsg]);
      setIsWaiting(true);
      setStreamStatus('Thinking...');

      let assistantCreated = false;
      let streamErrorReceived = false;

      const upsertAssistant = (updater: (existing: AssistantMessage) => AssistantMessage) => {
        setMessages((prev) => {
          const idx = prev.findIndex((m) => m.id === assistantMsgId);
          if (idx === -1) {
            assistantCreated = true;
            const initial: AssistantMessage = {
              id: assistantMsgId,
              sender: 'assistant',
              content: '',
              timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
            };
            return [...prev, updater(initial)];
          }
          const copy = prev.slice();
          copy[idx] = updater(copy[idx]);
          return copy;
        });
      };

      try {
        const activeChips: ViewportContextChip[] = Array.isArray(chips) ? chips : [];
        await AssistantService.sendMessageStream(
          text,
          activeChips,
          conversationId,
          {
            onStatus: ({ label }) => {
              if (!abortController.signal.aborted) {
                setStreamStatus(label);
              }
            },
            onToken: (delta) => {
              if (abortController.signal.aborted) return;
              setStreamStatus('Streaming response...');
              upsertAssistant((existing) => ({
                ...existing,
                content: existing.content + delta,
              }));
            },
            onToolCall: (toolActivity) => {
              if (abortController.signal.aborted) return;
              setStreamStatus(
                toolActivity.status === 'running'
                  ? `Running ${toolActivity.toolName}...`
                  : `${toolActivity.toolName}: ${toolActivity.status}`
              );
              upsertAssistant((existing) => ({
                ...existing,
                toolActivity,
              }));
            },
            onDone: (payload) => {
              if (abortController.signal.aborted) return;
              const lastTool =
                payload.toolCallsExecuted && payload.toolCallsExecuted.length > 0
                  ? payload.toolCallsExecuted[payload.toolCallsExecuted.length - 1]
                  : undefined;
              upsertAssistant((existing) => ({
                ...existing,
                content: payload.replyText || existing.content,
                messageId: payload.messageId,
                modelUsed: payload.modelUsed,
                ttftMs: payload.ttftMs ?? undefined,
                totalMs: payload.totalMs,
                toolActivity: lastTool
                  ? {
                      toolName: lastTool.tool_name,
                      status: lastTool.status,
                      summary: lastTool.summary,
                    }
                  : existing.toolActivity,
              }));
              AssistantService.listConversations()
                .then((list) => setConversations(list))
                .catch(() => {});
              // Flush completed reply immediately so refresh never loses it
              setTimeout(() => flushMessagesToStorage(), 0);
            },
            onError: ({ message }) => {
              if (abortController.signal.aborted) return;
              streamErrorReceived = true;
              upsertAssistant((existing) => ({
                ...existing,
                content: existing.content
                  ? `${existing.content}\n\n⚠️ ${message}`
                  : `⚠️ ${message}`,
              }));
              setTimeout(() => flushMessagesToStorage(), 0);
            },
          },
          abortController.signal
        );
      } catch (err) {
        if (abortController.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
          return;
        }
        if (!streamErrorReceived && !assistantCreated) {
          const errorMsg: AssistantMessage = {
            id: `msg_err_${Date.now()}`,
            sender: 'assistant',
            content: '⚠️ Unable to process query. Please check your network and try again.',
            timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          };
          setMessages((prev) => [...prev, errorMsg]);
        }
      } finally {
        if (streamAbortRef.current === abortController) {
          streamAbortRef.current = null;
          setIsWaiting(false);
          setStreamStatus(null);
        }
      }
    },
    [conversationId, flushMessagesToStorage]
  );

  // Approve Staged Action
  const approveAction = useCallback(async (actionId: string, ticket: string) => {
    setIsProcessingAction(true);

    // 1. Optimistic transition to PENDING_EXECUTION
    setMessages((prev) =>
      prev.map((msg) => {
        if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
          return {
            ...msg,
            stagedAction: {
              ...msg.stagedAction,
              status: 'PENDING_EXECUTION',
            },
          };
        }
        return msg;
      })
    );

    // 2. Tracked brief step to EXECUTING (cleared cleanly when action resolves or unmounts)
    if (actionExecutingTimerRef.current) {
      clearTimeout(actionExecutingTimerRef.current);
    }
    actionExecutingTimerRef.current = setTimeout(() => {
      actionExecutingTimerRef.current = null;
      setMessages((prev) =>
        prev.map((msg) => {
          if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
            return {
              ...msg,
              stagedAction: {
                ...msg.stagedAction,
                status: 'EXECUTING',
              },
            };
          }
          return msg;
        })
      );
    }, 400);

    // 3. Dispatch to Execution Engine
    try {
      const result = await AssistantService.executeAction(actionId, ticket);
      if (actionExecutingTimerRef.current) {
        clearTimeout(actionExecutingTimerRef.current);
        actionExecutingTimerRef.current = null;
      }

      setMessages((prev) =>
        prev.map((msg) => {
          if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
            return {
              ...msg,
              stagedAction: {
                ...msg.stagedAction,
                status: result.status,
                providerEventId: result.providerId,
                externalLink: result.externalLink,
                failureReason: result.failureReason,
                safeToRetry: result.status === 'FAILED',
              },
            };
          }
          return msg;
        })
      );
    } catch {
      if (actionExecutingTimerRef.current) {
        clearTimeout(actionExecutingTimerRef.current);
        actionExecutingTimerRef.current = null;
      }
      setMessages((prev) =>
        prev.map((msg) => {
          if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
            return {
              ...msg,
              stagedAction: {
                ...msg.stagedAction,
                status: 'FAILED',
                failureReason: 'Execution request failed. Safe to retry.',
                safeToRetry: true,
              },
            };
          }
          return msg;
        })
      );
    } finally {
      setIsProcessingAction(false);
    }
  }, []);

  // Reject Staged Action
  const rejectAction = useCallback((actionId: string) => {
    setMessages((prev) =>
      prev.map((msg) => {
        if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
          return {
            ...msg,
            stagedAction: {
              ...msg.stagedAction,
              status: 'FAILED',
              failureReason: 'Action was rejected by user.',
              safeToRetry: false,
            },
          };
        }
        return msg;
      })
    );
  }, []);

  // Retry Action
  const retryAction = useCallback(async (actionId: string) => {
    // Reset to STAGED with a fresh mock ticket
    setMessages((prev) =>
      prev.map((msg) => {
        if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
          return {
            ...msg,
            stagedAction: {
              ...msg.stagedAction,
              status: 'STAGED',
              approvalTicket: `tkt_retry_${Date.now()}`,
              expiresAt: new Date(Date.now() + 180 * 1000).toISOString(),
              failureReason: undefined,
            },
          };
        }
        return msg;
      })
    );
  }, []);

  // Update Action Parameters (e.g. from draft inline edit)
  const updateActionParameters = useCallback((actionId: string, updatedParams: Record<string, any>) => {
    setMessages((prev) =>
      prev.map((msg) => {
        if (msg.stagedAction && msg.stagedAction.actionId === actionId) {
          return {
            ...msg,
            stagedAction: {
              ...msg.stagedAction,
              parameters: updatedParams,
            },
          };
        }
        return msg;
      })
    );
  }, []);

  // Count active staged actions
  const activeStagedCount = messages.filter(
    (m) => m.stagedAction && m.stagedAction.status === 'STAGED'
  ).length;

  return {
    isOpen,
    isMinimized,
    position,
    updatePosition,
    messages,
    conversationId,
    isWaiting,
    streamStatus,
    isProcessingAction,
    activeStagedCount,
    isHistoryOpen,
    conversations,
    isLoadingHistory,
    toggleOpen,
    minimize,
    restore,
    close,
    stopGeneration,
    clearHistory,
    startNewChat,
    toggleHistory,
    loadConversation,
    deleteConversation,
    refreshConversations,
    sendMessage,
    approveAction,
    rejectAction,
    retryAction,
    updateActionParameters,
  };
}
