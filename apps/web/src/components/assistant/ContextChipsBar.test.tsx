import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { ContextChipsBar } from './ContextChipsBar';
import { ViewportContextChip } from './types';

describe('ContextChipsBar Component', () => {
  const chips: ViewportContextChip[] = [
    {
      id: 'chip_job_01',
      type: 'APPLICATION',
      label: 'Stripe · Senior Eng',
      data: {},
    },
    {
      id: 'chip_recruiter_01',
      type: 'CONTACT',
      label: 'Sarah Lin',
      data: {},
    },
  ];

  it('renders nothing when chips array is empty', () => {
    const { container } = render(
      <ContextChipsBar chips={[]} onDismissChip={vi.fn()} onClearAll={vi.fn()} />
    );
    expect(container.firstChild).toBeNull();
  });

  it('renders chips and triggers individual dismissal', () => {
    const onDismissChip = vi.fn();
    render(
      <ContextChipsBar chips={chips} onDismissChip={onDismissChip} onClearAll={vi.fn()} />
    );

    expect(screen.getByText('Stripe · Senior Eng')).toBeInTheDocument();
    expect(screen.getByText('Sarah Lin')).toBeInTheDocument();

    const dismissFirst = screen.getByLabelText('Remove context for Stripe · Senior Eng');
    fireEvent.click(dismissFirst);
    expect(onDismissChip).toHaveBeenCalledWith('chip_job_01');
  });

  it('triggers Clear all when clicked', () => {
    const onClearAll = vi.fn();
    render(
      <ContextChipsBar chips={chips} onDismissChip={vi.fn()} onClearAll={onClearAll} />
    );

    const clearAllBtn = screen.getByText('Clear all');
    fireEvent.click(clearAllBtn);
    expect(onClearAll).toHaveBeenCalledTimes(1);
  });
});
