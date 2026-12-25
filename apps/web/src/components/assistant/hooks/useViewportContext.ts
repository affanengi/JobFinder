import { useState, useEffect, useCallback } from 'react';
import { ViewportContextChip } from '../types';

function readCurrentRoute(): string {
  if (typeof window === 'undefined') return '/';
  const rawHash = window.location.hash.replace(/^#/, '').trim();
  if (rawHash) {
    return rawHash.startsWith('/') ? rawHash : `/${rawHash}`;
  }
  return window.location.pathname || '/';
}

function buildRouteChips(route: string): ViewportContextChip[] {
  const [pathOnly] = route.split('?');
  const path = pathOnly.toLowerCase();
  const segments = path.split('/').filter(Boolean);
  const primary = segments[0] || 'dashboard';

  if (primary === 'applications') {
    return [
      {
        id: 'route_applications',
        type: 'ROUTE',
        label: 'Applications Board',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'opportunities') {
    return [
      {
        id: 'route_opportunities',
        type: 'ROUTE',
        label: 'Opportunities',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'companies') {
    if (segments[1] && segments[2] === 'contacts' && segments[3]) {
      return [
        {
          id: 'route_contact_outreach',
          type: 'ROUTE',
          label: 'Contact Outreach',
          data: { path: pathOnly, companyKey: segments[1], contactId: segments[3] },
        },
      ];
    }
    if (segments[1]) {
      return [
        {
          id: `route_company_${segments[1].replace(/[^a-z0-9]/gi, '_')}`,
          type: 'ROUTE',
          label: `Company Profile · ${decodeURIComponent(segments[1])}`,
          data: { path: pathOnly, companyKey: segments[1] },
        },
      ];
    }
    return [
      {
        id: 'route_companies',
        type: 'ROUTE',
        label: 'Companies & Contacts',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'profile') {
    return [
      {
        id: 'route_profile',
        type: 'ROUTE',
        label: 'Master Profile View',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'resumes') {
    return [
      {
        id: 'route_resumes',
        type: 'ROUTE',
        label: 'Tailored Resumes',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'scanner') {
    return [
      {
        id: 'route_scanner',
        type: 'ROUTE',
        label: 'ATS Resume Studio',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'ai-activity') {
    return [
      {
        id: 'route_ai_activity',
        type: 'ROUTE',
        label: 'Recent AI Activities',
        data: { path: pathOnly },
      },
    ];
  }

  if (primary === 'settings') {
    return [
      {
        id: 'route_settings',
        type: 'ROUTE',
        label: 'Settings',
        data: { path: pathOnly },
      },
    ];
  }

  return [
    {
      id: `route_${primary.replace(/[^a-z0-9]/gi, '_') || 'dashboard'}`,
      type: 'ROUTE',
      label: primary === 'dashboard' || pathOnly === '/' ? 'Dashboard' : primary,
      data: { path: pathOnly },
    },
  ];
}

export function useViewportContext() {
  const [route, setRoute] = useState<string>(readCurrentRoute);
  const [chips, setChips] = useState<ViewportContextChip[]>([]);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(new Set());

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const syncRoute = () => setRoute(readCurrentRoute());
    window.addEventListener('hashchange', syncRoute);
    window.addEventListener('popstate', syncRoute);
    return () => {
      window.removeEventListener('hashchange', syncRoute);
      window.removeEventListener('popstate', syncRoute);
    };
  }, []);

  useEffect(() => {
    const newChips = buildRouteChips(route);
    setChips(newChips.filter((c) => !dismissedIds.has(c.id)));
  }, [route, dismissedIds]);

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
