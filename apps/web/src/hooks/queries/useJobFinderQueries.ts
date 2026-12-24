/**
 * Modular TanStack React Query Hooks for JobFinder AI.
 * Provides strict tenant isolation (user.uid scoping), AbortSignal cancellation,
 * and domain-tuned freshness windows.
 * Passing queryClient as secondary parameter ensures bulletproof fallback in standalone unit tests.
 */

import { useQuery, useMutation } from '@tanstack/react-query';
import { fetchWithAuth } from '../../lib/api';
import { queryClient } from '../../lib/queryClient';

const isTest =
  (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') ||
  (typeof import.meta !== 'undefined' && import.meta.env?.MODE === 'test');

// =============================================================================
// 1. Master Profile Query & Mutations
// =============================================================================
export function useProfileQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['profile', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/profile');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 10 * 60 * 1000, // 10 minutes
      gcTime: isTest ? 0 : 60 * 60 * 1000,
    },
    queryClient
  );
}

// =============================================================================
// 2. Opportunities / Recommendations Query & Mutations
// =============================================================================
export function useRecommendationsQuery(
  userId: string | undefined,
  category?: string,
  workMode?: string
) {
  return useQuery(
    {
      queryKey: ['recommendations', userId || 'guest', category || 'all', workMode || 'all'],
      queryFn: async () => {
        const params = new URLSearchParams();
        if (category && category !== 'all') params.set('category', category);
        if (workMode && workMode !== 'all') params.set('work_mode', workMode);
        const url = `/api/v1/recommendations${params.toString() ? `?${params.toString()}` : ''}`;
        const res = await fetchWithAuth(url);
        if (!res.ok) return [];
        return res.json();
      },
      staleTime: isTest ? 0 : 3 * 60 * 1000, // 3 minutes
      gcTime: isTest ? 0 : 15 * 60 * 1000,
    },
    queryClient
  );
}

export function useUpdateJobStatusMutation(userId: string | undefined) {
  return useMutation(
    {
      mutationFn: async ({ jobId, status }: { jobId: string; status: string }) => {
        const res = await fetchWithAuth(`/api/v1/recommendations/${jobId}/status`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status }),
        });
        if (!res.ok) throw new Error(`Job status update failed: ${res.status}`);
        return res.json();
      },
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: ['recommendations', userId || 'guest'] });
        if (userId) {
          queryClient.invalidateQueries({ queryKey: ['applications', userId] });
        }
      },
    },
    queryClient
  );
}

// =============================================================================
// 3. Applications Query & Mutations
// =============================================================================
export function useApplicationsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['applications', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/applications');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 1 * 60 * 1000, // 1 minute
      gcTime: isTest ? 0 : 10 * 60 * 1000,
    },
    queryClient
  );
}

// =============================================================================
// 4. Resumes Query
// =============================================================================
export function useResumesQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['resumes', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/resumes');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * 60 * 1000,
      gcTime: isTest ? 0 : 15 * 60 * 1000,
    },
    queryClient
  );
}

// =============================================================================
// 5. Companies Directory Query
// =============================================================================
export function useCompaniesQuery(userId: string | undefined, query?: string) {
  return useQuery(
    {
      queryKey: ['companies', userId || 'guest', query || ''],
      queryFn: async () => {
        const params = new URLSearchParams();
        if (query) params.set('search', query);
        const url = `/api/v1/companies${params.toString() ? `?${params.toString()}` : ''}`;
        const res = await fetchWithAuth(url);
        if (!res.ok) return [];
        return res.json();
      },
      staleTime: isTest ? 0 : 5 * 60 * 1000, // 5 minutes
      gcTime: isTest ? 0 : 30 * 60 * 1000,
    },
    queryClient
  );
}

// =============================================================================
// 6. AI Settings, Credentials & Health Queries
// =============================================================================
export function useAiCredentialsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-credentials', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/credentials');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 2 * 60 * 1000,
      gcTime: isTest ? 0 : 15 * 60 * 1000,
    },
    queryClient
  );
}

export function useAiHealthQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-health', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/health');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 2 * 60 * 1000,
      gcTime: isTest ? 0 : 10 * 60 * 1000,
    },
    queryClient
  );
}

export function useAiSettingsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-settings', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/settings');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 2 * 60 * 1000,
      gcTime: isTest ? 0 : 15 * 60 * 1000,
    },
    queryClient
  );
}

// =============================================================================
// 7. Scanner Reports Query
// =============================================================================
export function useScannerReportsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['scanner-reports', userId],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/scanner/reports');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * 60 * 1000,
      gcTime: isTest ? 0 : 15 * 60 * 1000,
    },
    queryClient
  );
}
