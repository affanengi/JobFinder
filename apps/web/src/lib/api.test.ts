import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fetchWithAuth, getFreshToken, abortAllRequests } from './api';
import { auth } from './firebase';

vi.mock('./firebase', () => ({
  auth: {
    currentUser: {
      uid: 'test-user-123',
      getIdToken: vi.fn(),
    },
    authStateReady: vi.fn().mockResolvedValue(undefined),
  },
}));

describe('fetchWithAuth and Token Recovery Interceptor', () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    global.fetch = originalFetch;
    abortAllRequests();
  });

  it('attaches Bearer token and X-User-Id header to outgoing requests', async () => {
    (auth.currentUser?.getIdToken as any).mockResolvedValueOnce('initial-token');
    global.fetch = vi.fn().mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), { status: 200 })
    );

    const res = await fetchWithAuth('/api/v1/profile');
    expect(res.status).toBe(200);

    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [url, init] = (global.fetch as any).mock.calls[0];
    expect(url).toBe('/api/v1/profile');
    const headers = init.headers as Headers;
    expect(headers.get('Authorization')).toBe('Bearer initial-token');
    expect(headers.get('X-User-Id')).toBe('test-user-123');
  });

  it('transparently refreshes token and retries once on 401 TOKEN_EXPIRED', async () => {
    // 1st token read
    (auth.currentUser?.getIdToken as any).mockResolvedValueOnce('stale-token');
    // 2nd forced token refresh read via getIdToken(true)
    (auth.currentUser?.getIdToken as any).mockResolvedValueOnce('refreshed-fresh-token');

    // 1st response: 401 with TOKEN_EXPIRED header
    const response401 = new Response(JSON.stringify({ detail: 'Token expired' }), {
      status: 401,
      headers: {
        'X-Error-Code': 'TOKEN_EXPIRED',
        'WWW-Authenticate': 'Bearer error="invalid_token", error_description="TOKEN_EXPIRED"',
      },
    });

    // 2nd response: 200 OK
    const response200 = new Response(JSON.stringify({ profile: 'recovered' }), {
      status: 200,
    });

    global.fetch = vi
      .fn()
      .mockResolvedValueOnce(response401)
      .mockResolvedValueOnce(response200);

    const res = await fetchWithAuth('/api/v1/profile');
    expect(res.status).toBe(200);
    expect(global.fetch).toHaveBeenCalledTimes(2);

    // Verify forced token refresh was called
    expect(auth.currentUser?.getIdToken).toHaveBeenCalledWith(true);

    // Verify 2nd request had refreshed token
    const [, retryInit] = (global.fetch as any).mock.calls[1];
    expect((retryInit.headers as Headers).get('Authorization')).toBe('Bearer refreshed-fresh-token');
  });

  it('does NOT retry when 401 has non-expired code (e.g. INVALID_CREDENTIALS)', async () => {
    (auth.currentUser?.getIdToken as any).mockResolvedValueOnce('invalid-token');

    const response401 = new Response(JSON.stringify({ detail: 'Invalid credentials' }), {
      status: 401,
      headers: {
        'X-Error-Code': 'INVALID_CREDENTIALS',
      },
    });

    global.fetch = vi.fn().mockResolvedValueOnce(response401);

    const res = await fetchWithAuth('/api/v1/profile');
    expect(res.status).toBe(401);
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(auth.currentUser?.getIdToken).not.toHaveBeenCalledWith(true);
  });

  it('deduplicates concurrent refresh calls into a single flight', async () => {
    let resolveToken: (tok: string) => void;
    const tokenPromise = new Promise<string>((resolve) => {
      resolveToken = resolve;
    });

    (auth.currentUser?.getIdToken as any).mockImplementation((force?: boolean) => {
      if (force) return tokenPromise;
      return Promise.resolve('stale-token');
    });

    // Trigger two getFreshToken calls concurrently
    const p1 = getFreshToken();
    const p2 = getFreshToken();

    // Resolve the single background refresh
    resolveToken!('single-flight-fresh-token');

    const [t1, t2] = await Promise.all([p1, p2]);
    expect(t1).toBe('single-flight-fresh-token');
    expect(t2).toBe('single-flight-fresh-token');
    // getIdToken(true) should only have been called ONCE
    expect(auth.currentUser?.getIdToken).toHaveBeenCalledTimes(1);
  });
});
