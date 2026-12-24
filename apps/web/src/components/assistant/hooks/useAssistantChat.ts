import { useState, useEffect, useCallback } from 'react';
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
  const [isProcessingAction, setIsProcessingAction] = useState(false);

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

  // Sync messages to session storage
  useEffect(() => {
    try {
      sessionStorage.setItem(STORAGE_KEY_MESSAGES, JSON.stringify(messages));
    } catch {
      // Storage unavailable
    }
  }, [messages]);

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
        // Esc closes assistant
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
  }, [isOpen, isMinimized]);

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

  // Close Window — Resets active conversation to a brand new conversation for next open
  const close = useCallback(() => {
    setIsOpen(false);
    setIsMinimized(false);
    setIsHistoryOpen(false);
    const newId = generateConversationId();
    setConversationId(newId);
    setMessages([]);
    try {
      sessionStorage.removeItem(STORAGE_KEY_MESSAGES);
    } catch {}
  }, []);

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

  // Send User Message
  const sendMessage = useCallback(
    async (text: string, chips?: ViewportContextChip[] | string) => {
      const userMsg: AssistantMessage = {
        id: `msg_user_${Date.now()}`,
        sender: 'user',
        content: text,
        timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      };

      setMessages((prev) => [...prev, userMsg]);
      setIsWaiting(true);

      try {
        const activeChips: ViewportContextChip[] = Array.isArray(chips) ? chips : [];
        const response = await AssistantService.sendMessage(text, activeChips, conversationId);

        const assistantMsg: AssistantMessage = {
          id: `msg_assistant_${Date.now()}`,
          sender: 'assistant',
          content: response.replyText,
          timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          stagedAction: response.stagedAction,
          toolActivity: response.toolActivity,
        };

        setMessages((prev) => [...prev, assistantMsg]);
        // Update history cache in background
        AssistantService.listConversations()
          .then((list) => setConversations(list))
          .catch(() => {});
      } catch {
        const errorMsg: AssistantMessage = {
          id: `msg_err_${Date.now()}`,
          sender: 'assistant',
          content: '⚠️ Unable to process query. Please check your network and try again.',
          timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        };
        setMessages((prev) => [...prev, errorMsg]);
      } finally {
        setIsWaiting(false);
      }
    },
    [conversationId]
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

    // 2. Brief step to EXECUTING
    setTimeout(() => {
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
    isProcessingAction,
    activeStagedCount,
    isHistoryOpen,
    conversations,
    isLoadingHistory,
    toggleOpen,
    minimize,
    restore,
    close,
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
