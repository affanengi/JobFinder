export type CanonicalActionStatus =
  | 'STAGED'
  | 'PENDING_EXECUTION'
  | 'EXECUTING'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'UNCERTAIN_NEEDS_RECONCILIATION'
  | 'MANUAL_REVIEW_REQUIRED';

export type ActionCategory = 'GMAIL' | 'CALENDAR' | 'DRIVE' | 'INTERNAL';

export interface ViewportContextChip {
  id: string;
  type: 'ROUTE' | 'APPLICATION' | 'CONTACT' | 'FORM';
  label: string;
  icon?: string;
  data: Record<string, any>;
}

export interface StagedActionIntent {
  actionId: string;
  category: ActionCategory;
  actionType: string;
  status: CanonicalActionStatus;
  summary: string;
  parameters: Record<string, any>;
  truthLockGrounded: boolean;
  approvalTicket: string;
  expiresAt: string; // ISO 8601 string
  failureReason?: string;
  safeToRetry?: boolean;
  providerEventId?: string;
  externalLink?: string;
}

export interface ToolActivityItem {
  toolName: string;
  status: 'running' | 'completed' | 'failed';
  summary?: string;
}

export interface AssistantMessage {
  id: string;
  sender: 'user' | 'assistant' | 'system';
  content: string;
  timestamp: string;
  stagedAction?: StagedActionIntent;
  toolActivity?: ToolActivityItem;
  statusLabel?: string;
  modelUsed?: string;
  ttftMs?: number;
  totalMs?: number;
  messageId?: string;
}

export interface FloatingWindowCoordinates {
  x: number;
  y: number;
}

export interface AssistantWindowState {
  isOpen: boolean;
  isMinimized: boolean;
  position: FloatingWindowCoordinates;
  size: {
    width: number;
    height: number;
  };
}

export interface ConversationSummary {
  conversationId: string;
  title: string;
  createdAt: string;
  updatedAt: string;
  messageCount: number;
  lastMessage?: string;
}

export interface ConversationDetailMessage {
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
  toolCalls?: Array<{ tool_name: string; summary?: string; status?: string }>;
  contextChips?: Array<{ id: string; label: string }>;
}

export interface ConversationDetail {
  conversationId: string;
  messages: ConversationDetailMessage[];
  createdAt: string;
  updatedAt: string;
}
