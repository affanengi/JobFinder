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

export class AssistantService {
  /**
   * Send a chat message to the live backend /api/v1/assistant/chat endpoint.
   * Seamlessly falls back to MockAssistantService if offline, guest, or executing mock-staged actions.
   */
  public static async sendMessage(
    messageText: string,
    contextChips: ViewportContextChip[] = [],
    conversationId: string = 'default_active_conversation'
  ): Promise<AssistantChatResult> {
    const lower = messageText.toLowerCase();

    // For actions that stage write intents (strictly mock until Phase 3 Action Vault),
    // delegate directly to MockAssistantService so Phase 1 UI scenarios continue working seamlessly
    if (
      lower.includes('schedule') ||
      lower.includes('meeting') ||
      lower.includes('calendar') ||
      lower.includes('email') ||
      lower.includes('draft') ||
      lower.includes('outreach') ||
      lower.includes('drive') ||
      lower.includes('upload')
    ) {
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
      console.warn('[AssistantService] Live backend call failed; using mock fallback', err);
      return MockAssistantService.sendMessage(
        messageText,
        contextChips.map((c) => c.label).join(', ')
      );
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
