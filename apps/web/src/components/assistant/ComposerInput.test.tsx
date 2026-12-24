import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { ComposerInput } from './ComposerInput';

describe('ComposerInput Component', () => {
  it('renders textarea, allows typing, and submits on Enter key', () => {
    const onSendMessage = vi.fn();
    render(<ComposerInput onSendMessage={onSendMessage} />);

    const textarea = screen.getByPlaceholderText(/Ask JobFinder AI anything/i);
    fireEvent.change(textarea, { target: { value: 'What interviews do I have?' } });

    fireEvent.keyDown(textarea, { key: 'Enter', shiftKey: false });
    expect(onSendMessage).toHaveBeenCalledWith('What interviews do I have?');
    expect(textarea).toHaveValue('');
  });

  it('allows Shift+Enter for newline without sending', () => {
    const onSendMessage = vi.fn();
    render(<ComposerInput onSendMessage={onSendMessage} />);

    const textarea = screen.getByPlaceholderText(/Ask JobFinder AI anything/i);
    fireEvent.change(textarea, { target: { value: 'Line 1' } });

    fireEvent.keyDown(textarea, { key: 'Enter', shiftKey: true });
    expect(onSendMessage).not.toHaveBeenCalled();
  });

  it('disables input and send button when isWaiting is true', () => {
    render(<ComposerInput onSendMessage={vi.fn()} isWaiting={true} />);

    const textarea = screen.getByPlaceholderText(/Ask JobFinder AI anything/i);
    expect(textarea).toBeDisabled();
    const sendBtn = screen.getByLabelText('Send message');
    expect(sendBtn).toBeDisabled();
  });

  it('triggers onSelectPrompt when clicking a quick suggestion pill', () => {
    const onSelectPrompt = vi.fn();
    render(<ComposerInput onSendMessage={vi.fn()} onSelectPrompt={onSelectPrompt} />);

    const pill = screen.getByText('What interviews do I have this week?');
    fireEvent.click(pill);
    expect(onSelectPrompt).toHaveBeenCalledWith('What interviews do I have this week?');
  });
});
