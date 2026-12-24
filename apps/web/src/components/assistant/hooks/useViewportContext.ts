import { useState, useEffect, useCallback } from 'react';
import { useLocation } from 'react-router-dom';
import { ViewportContextChip } from '../types';

function useSafeLocation(): { pathname: string } {
  try {
    return useLocation();
  } catch {
    return { pathname: typeof window !== 'undefined' ? window.location?.pathname || '/' : '/' };
  }
}

export function useViewportContext() {
  const location = useSafeLocation();
  const [chips, setChips] = useState<ViewportContextChip[]>([]);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(new Set());

  // Harvest context based on current route and mock page context
  useEffect(() => {
    const newChips: ViewportContextChip[] = [];
    const path = location.pathname || '/';

    // 1. Current Route Chip
    if (path.includes('/applications')) {
      newChips.push({
        id: 'route_applications',
        type: 'ROUTE',
        label: 'Applications Board',
        data: { path },
      });
      newChips.push({
        id: 'app_stripe_sr_eng',
        type: 'APPLICATION',
        label: 'Stripe · Senior Eng',
        data: { company: 'Stripe', role: 'Senior Backend Engineer', status: 'INTERVIEWING' },
      });
      newChips.push({
        id: 'contact_sarah_lin',
        type: 'CONTACT',
        label: 'Sarah Lin (Recruiter)',
        data: { name: 'Sarah Lin', email: 'sarah.lin@stripe.com' },
      });
    } else if (path.includes('/contacts')) {
      newChips.push({
        id: 'route_contacts',
        type: 'ROUTE',
        label: 'Stakeholder Directory',
        data: { path },
      });
      newChips.push({
        id: 'contact_sarah_lin',
        type: 'CONTACT',
        label: 'Sarah Lin (Stripe)',
        data: { name: 'Sarah Lin', company: 'Stripe' },
      });
    } else if (path.includes('/profile')) {
      newChips.push({
        id: 'route_profile',
        type: 'ROUTE',
        label: 'Master Profile View',
        data: { path },
      });
    } else if (path.includes('/scanner')) {
      newChips.push({
        id: 'route_scanner',
        type: 'ROUTE',
        label: 'ATS Resume Studio',
        data: { path },
      });
    } else {
      newChips.push({
        id: `route_${path.replace(/[^a-z0-9]/gi, '_') || 'root'}`,
        type: 'ROUTE',
        label: path === '/' ? 'Dashboard' : path.slice(1),
        data: { path },
      });
    }

    // Filter out user-dismissed chips
    setChips(newChips.filter((c) => !dismissedIds.has(c.id)));
  }, [location.pathname, dismissedIds]);

  const dismissChip = useCallback((id: string) => {
    setDismissedIds((prev) => new Set([...prev, id]));
    setChips((prev) => prev.filter((c) => c.id !== id));
  }, []);

  const clearAllChips = useCallback(() => {
    setChips((prev) => {
      const ids = prev.map((c) => c.id);
      setDismissedIds((dPrev) => new Set([...dPrev, ...ids]));
      return [];
    });
  }, []);

  return {
    chips,
    dismissChip,
    clearAllChips,
  };
}
