import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, beforeEach } from 'vitest';
import { useViewportContext } from './useViewportContext';

describe('useViewportContext (hash-route tracking)', () => {
  beforeEach(() => {
    window.location.hash = '';
  });

  it('tracks custom hash navigation without mock Stripe/Sarah Lin chips', () => {
    window.location.hash = '#opportunities';
    const { result } = renderHook(() => useViewportContext());

    expect(result.current.chips).toHaveLength(1);
    expect(result.current.chips[0].id).toBe('route_opportunities');
    expect(result.current.chips[0].label).toBe('Opportunities');

    act(() => {
      window.location.hash = '#applications';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });

    expect(result.current.chips).toHaveLength(1);
    expect(result.current.chips[0].id).toBe('route_applications');
    expect(result.current.chips.some((c) => /Stripe|Sarah Lin/i.test(c.label))).toBe(false);

    act(() => {
      window.location.hash = '#companies/acme';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });

    expect(result.current.chips).toHaveLength(1);
    expect(result.current.chips[0].label).toBe('Company Profile · acme');

    act(() => {
      window.location.hash = '#companies/acme/contacts/c1?oppId=o1';
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });

    expect(result.current.chips).toHaveLength(1);
    expect(result.current.chips[0].label).toBe('Contact Outreach');
    expect(result.current.chips[0].data).toMatchObject({ companyKey: 'acme', contactId: 'c1' });
  });

  it('respects chip dismissal across route re-renders', () => {
    window.location.hash = '#scanner';
    const { result } = renderHook(() => useViewportContext());

    expect(result.current.chips).toHaveLength(1);
    act(() => {
      result.current.dismissChip('route_scanner');
    });

    expect(result.current.chips).toHaveLength(0);
  });
});
