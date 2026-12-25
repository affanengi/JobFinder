import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { ErrorBoundary } from './ErrorBoundary';

function Boom({ shouldThrow }: { shouldThrow: boolean }) {
  if (shouldThrow) {
    throw new Error('Chunk load failed');
  }
  return <div>Recovered view</div>;
}

describe('ErrorBoundary', () => {
  it('isolates render errors with dark-mode fallback and recovers on Try Again', () => {
    const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const onReset = vi.fn();

    const { rerender } = render(
      <ErrorBoundary sectionName="Scanner" onReset={onReset}>
        <Boom shouldThrow={true} />
      </ErrorBoundary>
    );

    expect(screen.getByText('Something went wrong rendering this section')).toBeInTheDocument();
    expect(screen.getByText('in Scanner')).toBeInTheDocument();
    expect(screen.getByText('Runtime Error Isolated')).toBeInTheDocument();

    // Expand technical details
    fireEvent.click(screen.getByRole('button', { name: /Show Technical Details/i }));
    expect(screen.getByText('Error: Chunk load failed')).toBeInTheDocument();

    // Fix child before triggering reset
    rerender(
      <ErrorBoundary sectionName="Scanner" onReset={onReset}>
        <Boom shouldThrow={false} />
      </ErrorBoundary>
    );
    fireEvent.click(screen.getByRole('button', { name: /Try Again/i }));

    expect(onReset).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Recovered view')).toBeInTheDocument();

    consoleSpy.mockRestore();
  });
});
