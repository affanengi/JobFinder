import { describe, it, expect, vi, beforeEach } from 'vitest';
import { AssistantService } from './assistantService';

const fetchWithAuthMock = vi.fn();

vi.mock('../lib/api', () => ({
  fetchWithAuth: (...args: any[]) => fetchWithAuthMock(...args),
}));

function makeSseStream(chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  let i = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      if (i < chunks.length) {
        controller.enqueue(chunks[i++]);
      } else {
        controller.close();
      }
    },
  });
}

describe('AssistantService SSE streaming & WS-B.6 mock hijack fix', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.unstubAllEnvs();
  });

  it('routes email/draft questions to the real backend stream when VITE_ENABLE_MOCK_ACTIONS is unset', async () => {
    const encoder = new TextEncoder();
    const body = makeSseStream([
      encoder.encode('event: status\r\ndata: {"phase":"routing","label":"Thinking..."}\r\n\r\n'),
      // Split UTF-8 chunk across two reads + multi-line data framing
      encoder.encode('event: token\ndata: {"delta":"Try "}\n\nevent: tok'),
      encoder.encode('en\ndata: {"delta":"this!"}\n\n'),
      encoder.encode('event: done\ndata: {"conversation_id":"c1","message_id":"m1","reply_text":"Try this!","model_used":"gemini-3.5-flash-lite","ttft_ms":95,"total_ms":150}\n\n'),
    ]);

    fetchWithAuthMock.mockResolvedValueOnce(
      new Response(body, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    );

    const statuses: string[] = [];
    const tokens: string[] = [];
    let donePayload: any = null;

    await AssistantService.sendMessageStream(
      'How should I draft an email to a recruiter?',
      [],
      'c1',
      {
        onStatus: (p) => statuses.push(p.label),
        onToken: (d) => tokens.push(d),
        onDone: (d) => {
          donePayload = d;
        },
      }
    );

    expect(fetchWithAuthMock).toHaveBeenCalledTimes(1);
    expect(fetchWithAuthMock.mock.calls[0][0]).toBe('/api/v1/assistant/chat/stream');
    expect(statuses).toEqual(['Thinking...']);
    expect(tokens.join('')).toBe('Try this!');
    expect(donePayload?.messageId).toBe('m1');
  });

  it('invokes onError when backend emits event: error', async () => {
    const encoder = new TextEncoder();
    const body = makeSseStream([
      encoder.encode('event: token\ndata: {"delta":"Partial "}\n\n'),
      encoder.encode('event: error\ndata: {"code":"AIServiceUnavailableError","message":"Stream interrupted."}\n\n'),
    ]);

    fetchWithAuthMock.mockResolvedValueOnce(new Response(body, { status: 200 }));

    const onError = vi.fn();
    await AssistantService.sendMessageStream('Hi', [], 'c1', { onError });

    expect(onError).toHaveBeenCalledWith({
      code: 'AIServiceUnavailableError',
      message: 'Stream interrupted.',
    });
  });

  it('stops cleanly when AbortSignal is aborted', async () => {
    const controller = new AbortController();
    fetchWithAuthMock.mockImplementationOnce(async (_url: string, init: RequestInit) => {
      controller.abort();
      init.signal?.throwIfAborted?.();
      throw new DOMException('Aborted', 'AbortError');
    });

    await expect(
      AssistantService.sendMessageStream('Hi', [], 'c1', {}, controller.signal)
    ).rejects.toThrow();
  });
});
