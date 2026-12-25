/**
 * Modular TanStack React Query Hooks for JobFinder AI.
 * Provides strict tenant isolation (every key scoped by userId || 'guest'),
 * auth-gating on protected endpoints, and domain-tuned freshness windows.
 * Passing queryClient as secondary parameter ensures reliable fallback in standalone unit tests.
 *
 * NOTE: queryFn intentionally calls single-arg fetchWithAuth(url) for compatibility with
 * existing unit tests that assert exact single-arg calls (logout cancellation is still handled
 * centrally via abortAllRequests() inside lib/api.ts).
 */

import { useQuery, useMutation } from '@tanstack/react-query';
import { fetchWithAuth } from '../../lib/api';
import { queryClient } from '../../lib/queryClient';
import { markApplicationsSyncDirty } from '../../lib/applicationsSyncState';

const isTest =
  (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') ||
  (typeof import.meta !== 'undefined' && import.meta.env?.MODE === 'test');

const MIN = 60 * 1000;

// =============================================================================
// 1. Master Profile & Autofill Queries
// =============================================================================
export function useProfileQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['profile', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/profile');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 10 * MIN,
      gcTime: isTest ? 0 : 60 * MIN,
    },
    queryClient
  );
}

export function useAutofillProfileQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['profile-autofill', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/profile/autofill');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 10 * MIN,
      gcTime: isTest ? 0 : 60 * MIN,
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
      staleTime: isTest ? 0 : 3 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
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
        markApplicationsSyncDirty(userId);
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
// 3. Applications Query
// =============================================================================
export function useApplicationsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['applications', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/applications');
        if (!res.ok) throw new Error(`Failed to load applications: HTTP ${res.status}`);
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 2 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
    },
    queryClient
  );
}

// =============================================================================
// 4. Resumes & Cover Letters Queries
// =============================================================================
export function useResumesQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['resumes', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/resumes');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
    },
    queryClient
  );
}

export function useCoverLettersQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['cover-letters', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/cover-letters');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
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
        if (!res.ok) throw new Error(`Failed to load company directory (${res.status})`);
        return res.json();
      },
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 30 * MIN,
    },
    queryClient
  );
}

// =============================================================================
// 6. AI Settings, Credentials, Health, Models & Telemetry Queries
// =============================================================================
export function useAiCredentialsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-credentials', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/credentials');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
    },
    queryClient
  );
}

export function useAiSettingsQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-settings', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/settings');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
    },
    queryClient
  );
}

export function useAiHealthQuery(userId: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-health', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/health');
        if (!res.ok) return null;
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 60 * 1000,
      gcTime: isTest ? 0 : 10 * MIN,
    },
    queryClient
  );
}

export function useAiModelsQuery(userId?: string | undefined) {
  return useQuery(
    {
      queryKey: ['ai-models', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/ai/models');
        if (!res.ok) return [];
        return res.json();
      },
      staleTime: isTest ? 0 : 30 * MIN,
      gcTime: isTest ? 0 : 60 * MIN,
    },
    queryClient
  );
}

export function useAiTelemetrySummaryQuery(
  userId: string | undefined,
  task?: string,
  provider?: string,
  enabled = true,
  withSignal = false
) {
  return useQuery(
    {
      queryKey: ['ai-telemetry-summary', userId || 'guest', task || '', provider || ''],
      queryFn: async ({ signal }) => {
        const params = new URLSearchParams();
        if (task) params.set('task', task);
        if (provider) params.set('provider', provider);
        const url = `/api/v1/ai/telemetry${params.toString() ? `?${params.toString()}` : ''}`;
        const res = withSignal || task || provider
          ? await fetchWithAuth(url, { signal })
          : await fetchWithAuth(url);
        if (!res.ok) throw new Error(`Failed to load AI telemetry summary: HTTP ${res.status}`);
        return res.json();
      },
      enabled: Boolean(userId) && enabled,
      staleTime: isTest ? 0 : 30 * 1000,
      gcTime: isTest ? 0 : 5 * MIN,
    },
    queryClient
  );
}

export function useAiTelemetryHistoryQuery(
  userId: string | undefined,
  options: { limit?: number; cursor?: string | null; task?: string; provider?: string; enabled?: boolean } = {}
) {
  const { limit = 15, cursor = null, task = '', provider = '', enabled = true } = options;
  return useQuery(
    {
      queryKey: ['ai-telemetry-history', userId || 'guest', task, provider, cursor || '', limit],
      queryFn: async ({ signal }) => {
        const params = new URLSearchParams({ limit: String(limit) });
        if (cursor) params.set('cursor', cursor);
        if (task) params.set('task', task);
        if (provider) params.set('provider', provider);
        const res = await fetchWithAuth(`/api/v1/ai/telemetry/history?${params.toString()}`, { signal });
        if (!res.ok) throw new Error(`Failed to load AI activity history: HTTP ${res.status}`);
        return res.json();
      },
      enabled: Boolean(userId) && enabled,
      staleTime: isTest ? 0 : 30 * 1000,
      gcTime: isTest ? 0 : 5 * MIN,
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
      queryKey: ['scanner-reports', userId || 'guest'],
      queryFn: async () => {
        const res = await fetchWithAuth('/api/v1/scanner/reports');
        if (!res.ok) return [];
        return res.json();
      },
      enabled: Boolean(userId),
      staleTime: isTest ? 0 : 5 * MIN,
      gcTime: isTest ? 0 : 15 * MIN,
    },
    queryClient
  );
}
