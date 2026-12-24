/**
 * Authoritative TanStack React Query Client configuration for JobFinder AI.
 * Provides unified caching policies, request deduplication, and zero-provider-leak isolation.
 * Automatically zeroes staleTime and purges query cache before each test in Vitest environments.
 */

import { QueryClient } from '@tanstack/react-query';

const isTest =
  (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') ||
  (typeof import.meta !== 'undefined' && import.meta.env?.MODE === 'test');

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: isTest ? 0 : 5 * 60 * 1000, // 0 in tests, 5m in production
      gcTime: isTest ? 0 : 30 * 60 * 1000, // 0 in tests, 30m in production
      refetchOnWindowFocus: false, // Prevent distracting spinners when switching tabs
      refetchOnReconnect: true, // Auto-revalidate when internet connection restores
      retry: isTest ? false : 1, // At most 1 automatic retry in production, 0 in tests
    },
    mutations: {
      retry: false, // Do not auto-retry mutations to prevent duplicate side effects
    },
  },
});
