import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { useAssistantChat } from './useAssistantChat';
import { AssistantService } from '../../../services/assistantService';
import { ChatMessageItem } from '../ChatMessageItem';
import { MarkdownRenderer } from '../MarkdownRenderer';

vi.mock('../../../services/assistantService', () => ({
  AssistantService: {
    sendMessageStream: vi.fn(),
    listConversations: vi.fn().mockResolvedValue([]),
    getConversationDetail: vi.fn(),
    deleteConversation: vi.fn(),
    executeAction: vi.fn(),
  },
}));

describe('Wave 4 Assistant UI render hygiene', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('wraps ChatMessageItem and MarkdownRenderer with React.memo', () => {
    expect((ChatMessageItem as any).$$typeof).toBe(Symbol.for('react.memo'));
    expect((MarkdownRenderer as any).$$typeof).toBe(Symbol.for('react.memo'));
  });

  it('debounces sessionStorage writes during rapid streaming tokens and flushes on done', async () => {
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');
    let callbacksRef: any = null;
    let resolveStream!: () => void;

    vi.mocked(AssistantService.sendMessageStream).mockImplementationOnce(
      async (_msg, _chips, _convId, callbacks) => {
        callbacksRef = callbacks;
        await new Promise<void>((res) => {
          resolveStream = res;
        });
      }
    );

    const { result } = renderHook(() => useAssistantChat());
    // Ignore initial mount timer
    act(() => {
      vi.advanceTimersByTime(350);
    });
    setItemSpy.mockClear();

    act(() => {
      result.current.sendMessage('Hi');
    });

    // Rapid burst of 5 token updates within 50ms
    act(() => {
      callbacksRef.onToken('H');
      callbacksRef.onToken('e');
      callbacksRef.onToken('l');
      callbacksRef.onToken('l');
      callbacksRef.onToken('o');
    });

    // Before 300ms debounce expires, NO synchronous JSON.stringify write fired
    expect(setItemSpy).not.toHaveBeenCalled();

    // Flush immediately on done
    act(() => {
      callbacksRef.onDone({
        conversationId: result.current.conversationId,
        messageId: 'm1',
        replyText: 'Hello',
      });
      resolveStream();
      vi.advanceTimersByTime(10);
    });

    expect(setItemSpy).toHaveBeenCalledTimes(1);
    const saved = JSON.parse(setItemSpy.mock.calls[0][1] as string);
    expect(saved[1].content).toBe('Hello');
    setItemSpy.mockRestore();
  });

  it('clears optimistic 400ms EXECUTING timer cleanly when action completes early', async () => {
    vi.mocked(AssistantService.executeAction).mockResolvedValueOnce({
      status: 'SUCCEEDED',
      providerId: 'evt_1',
    });

    const { result } = renderHook(() => useAssistantChat());

    // Seed a staged action message via sessionStorage
    sessionStorage.setItem(
      'jobfinder_assistant_messages_v1',
      JSON.stringify([
        {
          id: 'm_act',
          sender: 'assistant',
          content: 'Ready',
          timestamp: '12:00',
          stagedAction: {
            actionId: 'act_1',
            category: 'CALENDAR',
            actionType: 'create_event',
            status: 'STAGED',
            summary: 'Book call',
            parameters: {},
            truthLockGrounded: true,
            approvalTicket: 'tkt_1',
            expiresAt: new Date(Date.now() + 60000).toISOString(),
          },
        },
      ])
    );

    const { result: seeded } = renderHook(() => useAssistantChat());

    await act(async () => {
      await seeded.current.approveAction('act_1', 'tkt_1');
    });

    // Advance past 400ms — must NOT overwrite SUCCEEDED back to EXECUTING
    act(() => {
      vi.advanceTimersByTime(500);
    });

    expect(seeded.current.messages[0].stagedAction?.status).toBe('SUCCEEDED');
    expect(result.current).toBeDefined();
  });
});
