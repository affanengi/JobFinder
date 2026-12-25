import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useAssistantChat } from './useAssistantChat';
import { AssistantService } from '../../../services/assistantService';

vi.mock('../../../services/assistantService', () => ({
  AssistantService: {
    sendMessageStream: vi.fn(),
    listConversations: vi.fn().mockResolvedValue([]),
    getConversationDetail: vi.fn(),
    deleteConversation: vi.fn(),
    executeAction: vi.fn(),
  },
}));

describe('useAssistantChat SSE streaming', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it('appends progressive tokens and updates live streamStatus', async () => {
    let capturedCallbacks: any = null;
    let resolveStream!: () => void;

    vi.mocked(AssistantService.sendMessageStream).mockImplementationOnce(
      async (_msg, _chips, _convId, callbacks) => {
        capturedCallbacks = callbacks;
        await new Promise<void>((res) => {
          resolveStream = res;
        });
      }
    );

    const { result } = renderHook(() => useAssistantChat());

    act(() => {
      result.current.sendMessage('Hi, how are you?');
    });

    expect(result.current.isWaiting).toBe(true);
    expect(result.current.streamStatus).toBe('Thinking...');

    act(() => {
      capturedCallbacks.onStatus({ phase: 'switching_backup', label: 'Switching to backup...' });
    });
    expect(result.current.streamStatus).toBe('Switching to backup...');

    act(() => {
      capturedCallbacks.onToken('Hello ');
    });
    expect(result.current.messages[1].content).toBe('Hello ');

    act(() => {
      capturedCallbacks.onToken('world!');
      capturedCallbacks.onDone({
        conversationId: result.current.conversationId,
        messageId: 'msg_1',
        replyText: 'Hello world!',
        modelUsed: 'gemini-3.5-flash-lite',
        ttftMs: 100,
        totalMs: 200,
      });
      resolveStream();
    });

    await act(async () => {
      await Promise.resolve();
    });

    expect(result.current.isWaiting).toBe(false);
    expect(result.current.streamStatus).toBeNull();
    expect(result.current.messages[1].content).toBe('Hello world!');
  });

  it('stopGeneration aborts the active stream cleanly', async () => {
    let capturedSignal: AbortSignal | undefined;
    let resolveStream!: () => void;

    vi.mocked(AssistantService.sendMessageStream).mockImplementationOnce(
      async (_msg, _chips, _convId, _callbacks, signal) => {
        capturedSignal = signal;
        await new Promise<void>((res) => {
          resolveStream = res;
        });
      }
    );

    const { result } = renderHook(() => useAssistantChat());

    act(() => {
      result.current.sendMessage('Long question');
    });

    expect(result.current.isWaiting).toBe(true);

    act(() => {
      result.current.stopGeneration();
      resolveStream();
    });

    await act(async () => {
      await Promise.resolve();
    });

    expect(capturedSignal?.aborted).toBe(true);
    expect(result.current.isWaiting).toBe(false);
    expect(result.current.streamStatus).toBeNull();
  });
});
