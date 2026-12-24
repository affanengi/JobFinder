import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { StagedActionCard } from './StagedActionCard';
import { StagedActionIntent } from './types';

describe('StagedActionCard Component', () => {
  const baseAction: StagedActionIntent = {
    actionId: 'act_test_01',
    category: 'GMAIL',
    actionType: 'SEND_EMAIL',
    status: 'STAGED',
    summary: 'Follow-Up Email to Recruiter',
    truthLockGrounded: true,
    approvalTicket: 'tkt_mock_01',
    expiresAt: new Date(Date.now() + 180000).toISOString(),
    parameters: {
      to_email: 'sarah.lin@stripe.com',
      subject: 'Interview Availability',
      body_html: 'Hi Sarah,\n\nI am available tomorrow at 2 PM.\n\nBest,\nCandidate',
    },
  };

  it('renders STAGED state with Diff table, Truth-Lock badge, and active buttons', () => {
    const onApprove = vi.fn();
    const onReject = vi.fn();

    render(
      <StagedActionCard
        action={baseAction}
        onApprove={onApprove}
        onReject={onReject}
      />
    );

    expect(screen.getByText('Follow-Up Email to Recruiter')).toBeInTheDocument();
    expect(screen.getByText('Requires Approval')).toBeInTheDocument();
    expect(screen.getByText('Grounded in Master Profile Evidence')).toBeInTheDocument();
    expect(screen.getByText('⚡ Approve & Execute')).toBeInTheDocument();
    expect(screen.getByText('Dismiss / Reject')).toBeInTheDocument();
    expect(screen.getByText(/Expires:/)).toBeInTheDocument();

    // Click Approve
    fireEvent.click(screen.getByText('⚡ Approve & Execute'));
    expect(onApprove).toHaveBeenCalledWith('act_test_01', 'tkt_mock_01');

    // Click Reject
    fireEvent.click(screen.getByText('Dismiss / Reject'));
    expect(onReject).toHaveBeenCalledWith('act_test_01');
  });

  it('renders EXECUTING state with blue loading indicator', () => {
    const action: StagedActionIntent = {
      ...baseAction,
      status: 'EXECUTING',
    };

    render(
      <StagedActionCard
        action={action}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Dispatching')).toBeInTheDocument();
    expect(screen.getByText(/Dispatching mutation to external provider/)).toBeInTheDocument();
    expect(screen.queryByText('⚡ Approve & Execute')).not.toBeInTheDocument();
  });

  it('renders SUCCEEDED state with confirmation badge and link', () => {
    const action: StagedActionIntent = {
      ...baseAction,
      status: 'SUCCEEDED',
      externalLink: 'https://mail.google.com',
    };

    render(
      <StagedActionCard
        action={action}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Executed')).toBeInTheDocument();
    expect(screen.getByText(/Operation successfully confirmed by provider/)).toBeInTheDocument();
    expect(screen.getByText('View')).toBeInTheDocument();
  });

  it('renders FAILED state with error message and retry button when safeToRetry is true', () => {
    const onRetry = vi.fn();
    const action: StagedActionIntent = {
      ...baseAction,
      status: 'FAILED',
      failureReason: 'Provider timeout 503',
      safeToRetry: true,
    };

    render(
      <StagedActionCard
        action={action}
        onApprove={vi.fn()}
        onReject={vi.fn()}
        onRetry={onRetry}
      />
    );

    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.getByText('Provider timeout 503')).toBeInTheDocument();
    const retryBtn = screen.getByText('Retry');
    expect(retryBtn).toBeInTheDocument();

    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalledWith('act_test_01');
  });

  it('renders UNCERTAIN_NEEDS_RECONCILIATION state with automated recovery info', () => {
    const action: StagedActionIntent = {
      ...baseAction,
      status: 'UNCERTAIN_NEEDS_RECONCILIATION',
    };

    render(
      <StagedActionCard
        action={action}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Reconciling')).toBeInTheDocument();
    expect(screen.getByText(/Verifying status with external provider/)).toBeInTheDocument();
  });

  it('renders MANUAL_REVIEW_REQUIRED state with manual verification prompt', () => {
    const action: StagedActionIntent = {
      ...baseAction,
      status: 'MANUAL_REVIEW_REQUIRED',
    };

    render(
      <StagedActionCard
        action={action}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Manual Check')).toBeInTheDocument();
    expect(screen.getByText('Provider Status Unconfirmed')).toBeInTheDocument();
  });

  it('renders Calendar conflict warning when has_conflict is true', () => {
    const calAction: StagedActionIntent = {
      ...baseAction,
      category: 'CALENDAR',
      actionType: 'CREATE_EVENT',
      summary: 'Tech Screen @ Stripe',
      parameters: {
        summary: 'Tech Screen @ Stripe',
        start_time_iso: '2026-11-05T14:00:00Z',
        end_time_iso: '2026-11-05T14:45:00Z',
        has_conflict: true,
        conflict_event_title: 'Team Sync',
        conflict_event_time: '2:00 PM – 2:30 PM',
      },
    };

    render(
      <StagedActionCard
        action={calAction}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Schedule Conflict Detected:')).toBeInTheDocument();
    expect(screen.getByText(/Overlaps with 'Team Sync'/)).toBeInTheDocument();
  });

  it('renders Drive upload preview with drive.file scope transparency notice', () => {
    const driveAction: StagedActionIntent = {
      ...baseAction,
      category: 'DRIVE',
      actionType: 'UPLOAD_RESUME',
      summary: 'Archive Resume to Drive',
      parameters: {
        file_name: 'Senior_Backend_Resume.pdf',
        target_folder: 'JobFinder AI / Archive',
      },
    };

    render(
      <StagedActionCard
        action={driveAction}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />
    );

    expect(screen.getByText('Senior_Backend_Resume.pdf')).toBeInTheDocument();
    expect(screen.getByText('drive.file scope')).toBeInTheDocument();
    expect(screen.getByText('Privacy Boundary:')).toBeInTheDocument();
  });
});
