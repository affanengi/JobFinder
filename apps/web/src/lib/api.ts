/**
 * API Client with automatic Firebase Auth Token & User-Id header propagation.
 */

import { auth } from './firebase';

const activeAbortControllers = new Set<AbortController>();
let refreshPromise: Promise<string | null> | null = null;

/**
 * Mutex-protected single-flight token refresh to prevent parallel refresh storms.
 */
export async function getFreshToken(): Promise<string | null> {
  const currentUser = auth?.currentUser;
  if (!currentUser) return null;
  if (!refreshPromise) {
    refreshPromise = (async () => {
      try {
        return await currentUser.getIdToken(true);
      } catch (err) {
        console.warn('Silent token refresh failed:', err);
        return null;
      } finally {
        refreshPromise = null;
      }
    })();
  }
  return refreshPromise;
}

export interface FetchWithAuthOptions extends RequestInit {
  _retryCount?: number;
}

/**
 * Aborts all active in-flight fetchWithAuth requests and clears the controller registry.
 * Called immediately during user sign-out to prevent stale responses from populating state.
 */
export function abortAllRequests(): void {
  for (const controller of activeAbortControllers) {
    try {
      controller.abort();
    } catch {
      // Ignore already aborted controllers
    }
  }
  activeAbortControllers.clear();
}

export async function fetchWithAuth(url: string, options: FetchWithAuthOptions = {}): Promise<Response> {
  // Await Firebase initial auth resolution if available
  if (typeof auth?.authStateReady === 'function') {
    try {
      await auth.authStateReady();
    } catch {
      // Continue if authStateReady is rejected
    }
  }

  const currentUser = auth.currentUser;
  let token: string | null = null;
  if (currentUser) {
    try {
      token = await currentUser.getIdToken();
    } catch {
      token = null;
    }
  }

  const headers = new Headers(options.headers || {});
  if (currentUser?.uid) {
    headers.set('X-User-Id', currentUser.uid);
  }
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  const controller = new AbortController();
  activeAbortControllers.add(controller);

  // Link caller-provided signal if present
  if (options.signal) {
    if (options.signal.aborted) {
      controller.abort();
    } else {
      options.signal.addEventListener('abort', () => controller.abort(), { once: true });
    }
  }

  try {
    const res = await fetch(url, {
      ...options,
      headers,
      signal: controller.signal,
    });

    // Check if response is 401 and eligible for token refresh retry
    if (res.status === 401 && (options._retryCount || 0) === 0 && currentUser) {
      const errCode = res.headers.get('X-Error-Code') || '';
      const wwwAuth = res.headers.get('WWW-Authenticate') || '';
      const isExpired =
        errCode === 'TOKEN_EXPIRED' ||
        wwwAuth.toLowerCase().includes('token_expired') ||
        wwwAuth.toLowerCase().includes('token expired');

      if (isExpired) {
        const freshToken = await getFreshToken();
        if (freshToken) {
          const retryHeaders = new Headers(options.headers || {});
          if (currentUser.uid) {
            retryHeaders.set('X-User-Id', currentUser.uid);
          }
          retryHeaders.set('Authorization', `Bearer ${freshToken}`);
          return await fetchWithAuth(url, {
            ...options,
            headers: retryHeaders,
            _retryCount: 1,
          });
        }
      }
    }

    return res;
  } finally {
    activeAbortControllers.delete(controller);
  }
}
