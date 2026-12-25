import { render, renderHook, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { queryClient } from '../../lib/queryClient';
import { fetchWithAuth } from '../../lib/api';
import {
  useAiHealthQuery,
  useCompaniesQuery,
  useUpdateJobStatusMutation,
} from './useJobFinderQueries';
import {
  clearApplicationsSyncState,
  hasApplicationsSyncedThisSession,
  markApplicationsSynced,
} from '../../lib/applicationsSyncState';
import { AuthProvider } from '../../context/AuthContext';
import type { User } from '../../lib/firebase';

vi.mock('../../lib/api', () => ({
  fetchWithAuth: vi.fn(),
  abortAllRequests: vi.fn(),
}));

const wrapper: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

describe('Wave 4 React Query & tenant isolation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    queryClient.clear();
    clearApplicationsSyncState();
  });

  it('does NOT fire useAiHealthQuery when signed out', async () => {
    renderHook(() => useAiHealthQuery(undefined), { wrapper });
    await new Promise((r) => setTimeout(r, 30));
    expect(fetchWithAuth).not.toHaveBeenCalled();
  });

  it('scopes companies query key strictly by userId || guest', async () => {
    vi.mocked(fetchWithAuth).mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify([{ companyKey: 'stripe', companyName: 'Stripe' }]), { status: 200 })
      )
    );

    const { result: guestRes } = renderHook(() => useCompaniesQuery(undefined), { wrapper });
    await waitFor(() => expect(guestRes.current.isSuccess).toBe(true));
    expect(queryClient.getQueryData(['companies', 'guest', ''])).toBeDefined();

    const { result: userRes } = renderHook(() => useCompaniesQuery('uid_abc'), { wrapper });
    await waitFor(() => expect(userRes.current.isSuccess).toBe(true));
    expect(queryClient.getQueryData(['companies', 'uid_abc', ''])).toBeDefined();
  });

  it('marks applications sync dirty after saving a job mutation', async () => {
    markApplicationsSynced('uid_1');
    expect(hasApplicationsSyncedThisSession('uid_1')).toBe(true);

    vi.mocked(fetchWithAuth).mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), { status: 200 })
    );

    const { result } = renderHook(() => useUpdateJobStatusMutation('uid_1'), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ jobId: 'job_42', status: 'saved' });
    });

    expect(hasApplicationsSyncedThisSession('uid_1')).toBe(false);
  });

  it('clears React Query cache and sync state when AuthProvider switches UID', () => {
    const userA = { uid: 'uid_A', getIdToken: async () => 'tok_a' } as unknown as User;
    const userB = { uid: 'uid_B', getIdToken: async () => 'tok_b' } as unknown as User;

    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <AuthProvider initialUser={userA}>
          <span>A</span>
        </AuthProvider>
      </QueryClientProvider>
    );

    queryClient.setQueryData(['profile', 'uid_A'], { fullName: 'Alice' });
    markApplicationsSynced('uid_A');
    expect(queryClient.getQueryData(['profile', 'uid_A'])).toBeDefined();
    expect(hasApplicationsSyncedThisSession('uid_A')).toBe(true);

    rerender(
      <QueryClientProvider client={queryClient}>
        <AuthProvider initialUser={userB}>
          <span>B</span>
        </AuthProvider>
      </QueryClientProvider>
    );

    expect(queryClient.getQueryData(['profile', 'uid_A'])).toBeUndefined();
    expect(hasApplicationsSyncedThisSession('uid_A')).toBe(false);
  });
});
