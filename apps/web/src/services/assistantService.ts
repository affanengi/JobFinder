import { fetchWithAuth } from '../lib/api';
import {
  CanonicalActionStatus,
  ConversationDetail,
  ConversationSummary,
  StagedActionIntent,
  ToolActivityItem,
  ViewportContextChip,
} from '../components/assistant/types';
import { MockAssistantService } from './mockAssistantService';

export interface AssistantChatResult {
  replyText: string;
  stagedAction?: StagedActionIntent;
  toolActivity?: ToolActivityItem;
  contextUsed?: string[];
}

export interface AssistantStreamDonePayload {
  conversationId: string;
  messageId?: string;
  replyText: string;
  toolCallsExecuted?: Array<{ tool_name: string; status: 'running' | 'completed' | 'failed'; summary?: string }>;
  contextUsed?: string[];
  modelUsed?: string;
  ttftMs?: number | null;
  totalMs?: number;
  mode?: string;
}

export interface AssistantStreamCallbacks {
  onStatus?: (payload: { phase: string; label: string }) => void;
  onToken?: (delta: string) => void;
  onToolCall?: (payload: ToolActivityItem) => void;
  onDone?: (payload: AssistantStreamDonePayload) => void;
  onError?: (payload: { code: string; message: string }) => void;
}

export function isMockActionsEnabled(): boolean {
  return import.meta.env.VITE_ENABLE_MOCK_ACTIONS === 'true';
}

function shouldRouteToMockActions(messageText: string): boolean {
  if (!isMockActionsEnabled()) {
    return false;
  }
  const lower = messageText.toLowerCase();
  return (
    lower.includes('schedule') ||
    lower.includes('meeting') ||
    lower.includes('calendar') ||
    lower.includes('email') ||
    lower.includes('draft') ||
    lower.includes('outreach') ||
    lower.includes('drive') ||
    lower.includes('upload')
  );
}

/**
 * Parse a single SSE frame (handles \r\n and \n, event:, and multi-line data: fields).
 */
function parseSseFrame(rawFrame: string): { event: string; data: string } | null {
  const lines = rawFrame.split(/\r?\n/);
  let eventName = 'message';
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(':')) continue;
    if (line.startsWith('event:')) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).trimStart());
    }
  }

  if (dataLines.length === 0) return null;
  return { event: eventName, data: dataLines.join('\n') };
}

export class AssistantService {
  /**
   * Send a chat message to the live backend /api/v1/assistant/chat endpoint.
   * Mock keyword routing is DISABLED by default (VITE_ENABLE_MOCK_ACTIONS=false).
   */
  public static async sendMessage(
    messageText: string,
    contextChips: ViewportContextChip[] = [],
    conversationId: string = 'default_active_conversation'
  ): Promise<AssistantChatResult> {
    if (shouldRouteToMockActions(messageText)) {
      return MockAssistantService.sendMessage(messageText, contextChips.map((c) => c.label).join(', '));
    }

    try {
      const response = await fetchWithAuth('/api/v1/assistant/chat', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          conversation_id: conversationId,
          message: messageText,
          context_chips: contextChips.map((c) => ({
            id: c.id,
            type: c.type,
            label: c.label,
            icon: c.icon,
            data: c.data || {},
          })),
          client_timestamp: new Date().toISOString(),
        }),
      });

      if (!response.ok) {
        throw new Error(`Assistant API responded with status ${response.status}`);
      }

      const data = await response.json();

      let toolActivity: ToolActivityItem | undefined = undefined;
      if (data.tool_calls_executed && data.tool_calls_executed.length > 0) {
        const lastTool = data.tool_calls_executed[data.tool_calls_executed.length - 1];
        toolActivity = {
          toolName: lastTool.tool_name,
          status: lastTool.status,
          summary: lastTool.summary,
        };
      }

      return {
        replyText: data.reply_text,
        stagedAction: data.staged_action || undefined,
        toolActivity,
        contextUsed: data.context_used,
      };
    } catch (err) {
      if (isMockActionsEnabled()) {
        console.warn('[AssistantService] Live backend call failed; using explicit mock demo fallback', err);
        return MockAssistantService.sendMessage(
          messageText,
          contextChips.map((c) => c.label).join(', ')
        );
      }
      throw err;
    }
  }

  /**
   * Stream a chat turn over SSE using fetchWithAuth + ReadableStream (Bearer auth compatible).
   * Handles split UTF-8 chunks, \r\n vs \n framing, multi-line data:, AbortSignal, and event: error.
   */
  public static async sendMessageStream(
    messageText: string,
    contextChips: ViewportContextChip[] = [],
    conversationId: string = 'default_active_conversation',
    callbacks: AssistantStreamCallbacks = {},
    signal?: AbortSignal
  ): Promise<void> {
    if (shouldRouteToMockActions(messageText)) {
      const mockRes = await MockAssistantService.sendMessage(
        messageText,
        contextChips.map((c) => c.label).join(', ')
      );
      if (signal?.aborted) return;
      if (mockRes.replyText) {
        callbacks.onToken?.(mockRes.replyText);
      }
      callbacks.onDone?.({
        conversationId,
        replyText: mockRes.replyText,
        contextUsed: [],
        modelUsed: 'mock-demo',
        mode: 'mock',
      });
      return;
    }

    const response = await fetchWithAuth('/api/v1/assistant/chat/stream', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
      },
      body: JSON.stringify({
        conversation_id: conversationId,
        message: messageText,
        context_chips: contextChips.map((c) => ({
          id: c.id,
          type: c.type,
          label: c.label,
          icon: c.icon,
          data: c.data || {},
        })),
        client_timestamp: new Date().toISOString(),
      }),
      signal,
    });

    if (!response.ok) {
      let detail = `Assistant stream failed with HTTP ${response.status}`;
      try {
        const errJson = await response.json();
        if (errJson?.detail) {
          detail = typeof errJson.detail === 'string' ? errJson.detail : JSON.stringify(errJson.detail);
        }
      } catch {
        // Non-JSON error body
      }
      callbacks.onError?.({ code: `HTTP_${response.status}`, message: detail });
      throw new Error(detail);
    }

    if (!response.body) {
      const errMsg = 'Streaming response body unavailable.';
      callbacks.onError?.({ code: 'NO_STREAM_BODY', message: errMsg });
      throw new Error(errMsg);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    const handleFrame = (rawFrame: string) => {
      const parsed = parseSseFrame(rawFrame);
      if (!parsed) return;
      let payload: any = null;
      try {
        payload = JSON.parse(parsed.data);
      } catch {
        return;
      }

      switch (parsed.event) {
        case 'status':
          callbacks.onStatus?.({
            phase: payload.phase || 'routing',
            label: payload.label || 'Thinking...',
          });
          break;
        case 'token':
          if (typeof payload.delta === 'string' && payload.delta.length > 0) {
            callbacks.onToken?.(payload.delta);
          }
          break;
        case 'tool_call':
          callbacks.onToolCall?.({
            toolName: payload.tool_name || 'tool',
            status: payload.status || 'running',
            summary: payload.summary,
          });
          break;
        case 'done':
          callbacks.onDone?.({
            conversationId: payload.conversation_id || conversationId,
            messageId: payload.message_id,
            replyText: payload.reply_text || '',
            toolCallsExecuted: payload.tool_calls_executed || [],
            contextUsed: payload.context_used || [],
            modelUsed: payload.model_used,
            ttftMs: payload.ttft_ms ?? null,
            totalMs: payload.total_ms,
            mode: payload.mode,
          });
          break;
        case 'error':
          callbacks.onError?.({
            code: payload.code || 'STREAM_ERROR',
            message: payload.message || 'The response stream was interrupted.',
          });
          break;
        default:
          break;
      }
    };

    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        // Split complete frames terminated by \n\n or \r\n\r\n
        const parts = buffer.split(/\r?\n\r?\n/);
        buffer = parts.pop() || '';
        for (const frame of parts) {
          if (frame.trim()) {
            handleFrame(frame);
          }
        }
      }

      // Flush remaining UTF-8 bytes and trailing frame
      buffer += decoder.decode();
      if (buffer.trim()) {
        handleFrame(buffer);
      }
    } catch (err) {
      if (signal?.aborted || (err instanceof DOMException && err.name === 'AbortError')) {
        return;
      }
      throw err;
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // Already released
      }
    }
  }

  /**
   * Action approval and execution:
   * Connects to live Phase 3 Action Vault endpoint (/api/v1/assistant/actions/:actionId/execute).
   * Seamlessly falls back to MockAssistantService if offline, unauthenticated, or mock-staged.
   */
  public static async executeAction(
    actionId: string,
    ticket: string
  ): Promise<{ status: CanonicalActionStatus; providerId?: string; externalLink?: string; failureReason?: string }> {
    try {
      const response = await fetchWithAuth(`/api/v1/assistant/actions/${encodeURIComponent(actionId)}/execute`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          approval_ticket: ticket,
        }),
      });

      if (!response.ok) {
        if (response.status === 404 || response.status === 401) {
          // If unauthenticated or mock-staged action, fall back to mock
          return MockAssistantService.executeAction(actionId, ticket);
        }
        const errorData = await response.json().catch(() => ({}));
        return {
          status: 'FAILED',
          failureReason: errorData.detail || `Action execution rejected with HTTP ${response.status}`,
        };
      }

      const data = await response.json();
      return {
        status: data.status as CanonicalActionStatus,
        providerId: data.provider_event_id,
        externalLink: data.external_link,
        failureReason: data.failure_reason,
      };
    } catch (err) {
      console.warn('[AssistantService] Live action execution failed; falling back to MockAssistantService', err);
      return MockAssistantService.executeAction(actionId, ticket);
    }
  }

  /**
   * List past conversations for the authenticated user.
   */
  public static async listConversations(): Promise<ConversationSummary[]> {
    try {
      const response = await fetchWithAuth('/api/v1/assistant/conversations');
      if (!response.ok) {
        return [];
      }
      const data = await response.json();
      return (data.conversations || []).map((c: any) => ({
        conversationId: c.conversation_id,
        title: c.title,
        createdAt: c.created_at,
        updatedAt: c.updated_at,
        messageCount: c.message_count,
        lastMessage: c.last_message,
      }));
    } catch (err) {
      console.warn('[AssistantService] Failed to fetch conversations:', err);
      return [];
    }
  }

  /**
   * Fetch complete message details of an existing conversation.
   */
  public static async getConversationDetail(conversationId: string): Promise<ConversationDetail | null> {
    try {
      const response = await fetchWithAuth(`/api/v1/assistant/conversations/${encodeURIComponent(conversationId)}`);
      if (!response.ok) {
        return null;
      }
      const data = await response.json();
      return {
        conversationId: data.conversation_id,
        createdAt: data.created_at,
        updatedAt: data.updated_at,
        messages: (data.messages || []).map((m: any) => ({
          role: m.role,
          content: m.content,
          timestamp: m.timestamp,
          toolCalls: m.tool_calls,
          contextChips: m.context_chips,
        })),
      };
    } catch (err) {
      console.warn('[AssistantService] Failed to load conversation detail:', err);
      return null;
    }
  }

  /**
   * Permanently delete a conversation from history.
   */
  public static async deleteConversation(conversationId: string): Promise<boolean> {
    try {
      const response = await fetchWithAuth(`/api/v1/assistant/conversations/${encodeURIComponent(conversationId)}`, {
        method: 'DELETE',
      });
      return response.ok;
    } catch (err) {
      console.warn('[AssistantService] Failed to delete conversation:', err);
      return false;
    }
  }
}
