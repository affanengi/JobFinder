import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { FloatingAssistantWindow } from './FloatingAssistantWindow';
import { AssistantMessage, StagedActionIntent } from './types';

describe('FloatingAssistantWindow Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  const createMockChatState = (overrides = {}) => {
    return {
      isOpen: true,
      isMinimized: false,
      position: { x: 200, y: 150 },
      updatePosition: vi.fn(),
      messages: [] as AssistantMessage[],
      conversationId: 'conv_test_001',
      isWaiting: false,
      isProcessingAction: false,
      activeStagedCount: 0,
      isHistoryOpen: false,
      conversations: [],
      isLoadingHistory: false,
      toggleOpen: vi.fn(),
      minimize: vi.fn(),
      restore: vi.fn(),
      close: vi.fn(),
      clearHistory: vi.fn(),
      startNewChat: vi.fn(),
      toggleHistory: vi.fn(),
      loadConversation: vi.fn(),
      deleteConversation: vi.fn(),
      refreshConversations: vi.fn(),
      sendMessage: vi.fn(),
      approveAction: vi.fn(),
      rejectAction: vi.fn(),
      retryAction: vi.fn(),
      updateActionParameters: vi.fn(),
      ...overrides,
    };
  };

  it('renders nothing when isOpen is false', () => {
    const chatState = createMockChatState({ isOpen: false });
    const { container } = render(<FloatingAssistantWindow chatState={chatState} />);
    expect(container.firstChild).toBeNull();
  });

  it('renders floating window dialog when isOpen is true', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    const dialog = screen.getByRole('dialog', { name: 'JobFinder AI Floating Copilot' });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveStyle({ left: '200px', top: '150px' });
    expect(screen.getByText('JobFinder AI')).toBeInTheDocument();
    expect(screen.getByLabelText('Reposition chat window')).toBeInTheDocument();
  });

  it('calls minimize when downward chevron button is clicked', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    const minimizeBtn = screen.getByLabelText('Minimize assistant');
    fireEvent.click(minimizeBtn);
    expect(chatState.minimize).toHaveBeenCalledTimes(1);
  });

  it('renders MinimizedAssistantBar with upward chevron when isMinimized is true', () => {
    const chatState = createMockChatState({ isMinimized: true });
    render(<FloatingAssistantWindow chatState={chatState} />);

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    const bar = screen.getByLabelText('Restore JobFinder AI assistant window');
    expect(bar).toBeInTheDocument();
    expect(screen.getByText('JobFinder AI')).toBeInTheDocument();

    fireEvent.click(bar);
    expect(chatState.restore).toHaveBeenCalledTimes(1);
  });

  it('calls close when close (X) button is clicked', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    const closeBtn = screen.getByLabelText('Close assistant');
    fireEvent.click(closeBtn);
    expect(chatState.close).toHaveBeenCalledTimes(1);
  });

  it('strictly excludes any expand/maximize button or full-screen assistant elements', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    expect(screen.queryByTitle(/maximize/i)).not.toBeInTheDocument();
    expect(screen.queryByTitle(/expand/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/maximize/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/expand/i)).not.toBeInTheDocument();
  });

  it('handles drag pointer events and updates position bounded to viewport', () => {
    const chatState = createMockChatState({
      position: { x: 100, y: 100 },
    });
    render(<FloatingAssistantWindow chatState={chatState} />);

    const dragHandle = screen.getByLabelText('Reposition chat window');

    act(() => {
      fireEvent.pointerDown(dragHandle, {
        button: 0,
        clientX: 120,
        clientY: 120,
        pointerId: 1,
      });
    });

    act(() => {
      fireEvent.pointerMove(window, {
        clientX: 170,
        clientY: 180,
        pointerId: 1,
      });
    });

    expect(chatState.updatePosition).toHaveBeenCalled();

    act(() => {
      fireEvent.pointerUp(window, { pointerId: 1 });
    });
  });

  it('renders conversation messages and staged action card', () => {
    const mockAction: StagedActionIntent = {
      actionId: 'act_test_01',
      category: 'CALENDAR',
      actionType: 'CREATE_EVENT',
      status: 'STAGED',
      summary: 'Tech Screen @ Stripe',
      truthLockGrounded: true,
      approvalTicket: 'tkt_mock_123',
      expiresAt: new Date(Date.now() + 180000).toISOString(),
      parameters: {
        summary: 'Tech Screen @ Stripe',
        start_time_iso: '2026-11-05T14:00:00Z',
        end_time_iso: '2026-11-05T14:45:00Z',
        attendees: ['sarah@stripe.com'],
      },
    };

    const messages: AssistantMessage[] = [
      {
        id: 'msg_1',
        sender: 'user',
        content: 'Schedule an interview tomorrow',
        timestamp: '10:00 AM',
      },
      {
        id: 'msg_2',
        sender: 'assistant',
        content: 'I have prepared your calendar event invitation below.',
        timestamp: '10:01 AM',
        stagedAction: mockAction,
      },
    ];

    const chatState = createMockChatState({ messages });
    render(<FloatingAssistantWindow chatState={chatState} />);

    expect(screen.getByText('Schedule an interview tomorrow')).toBeInTheDocument();
    expect(screen.getAllByText('Tech Screen @ Stripe')[0]).toBeInTheDocument();
    expect(screen.getByText('⚡ Approve & Execute')).toBeInTheDocument();
  });

  it('renders Hamburger Menu and Start New Chat buttons in the header', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    const historyBtn = screen.getByLabelText('Chat History');
    expect(historyBtn).toBeInTheDocument();
    fireEvent.click(historyBtn);
    expect(chatState.toggleHistory).toHaveBeenCalledTimes(1);

    const newChatBtn = screen.getByLabelText('Start New Chat');
    expect(newChatBtn).toBeInTheDocument();
    fireEvent.click(newChatBtn);
    expect(chatState.startNewChat).toHaveBeenCalledTimes(1);
  });

  it('renders Conversation History drawer when isHistoryOpen is true', () => {
    const mockConversations = [
      {
        conversationId: 'conv_1',
        title: 'Draft email to Sarah',
        createdAt: '2026-11-17T10:00:00Z',
        updatedAt: '2026-11-17T10:05:00Z',
        messageCount: 3,
        lastMessage: 'Sure, here is your outreach draft.',
      },
    ];

    const chatState = createMockChatState({
      isHistoryOpen: true,
      conversations: mockConversations,
    });
    render(<FloatingAssistantWindow chatState={chatState} />);

    expect(screen.getByText('Recent Conversations')).toBeInTheDocument();
    expect(screen.getByText('Draft email to Sarah')).toBeInTheDocument();
    expect(screen.getByText('Sure, here is your outreach draft.')).toBeInTheDocument();

    // Clicking conversation triggers loadConversation
    fireEvent.click(screen.getByText('Draft email to Sarah'));
    expect(chatState.loadConversation).toHaveBeenCalledWith('conv_1');
  });

  it('does NOT render ContextChipsBar display row in the floating window', () => {
    const chatState = createMockChatState();
    render(<FloatingAssistantWindow chatState={chatState} />);

    // Context chip label and dismiss button from ContextChipsBar must not be rendered
    expect(screen.queryByText(/CONTEXT:/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Dismiss all context chips/i)).not.toBeInTheDocument();
  });
});
