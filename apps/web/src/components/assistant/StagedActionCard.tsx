import React from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  XCircle,
  Clock,
  Loader2,
  RefreshCw,
  HelpCircle,
  ShieldCheck,
  ExternalLink,
  RotateCcw,
} from 'lucide-react';
import { StagedActionIntent, CanonicalActionStatus } from './types';
import { ActionCardTimer } from './ActionCardTimer';
import { GmailDraftPreview } from './GmailDraftPreview';
import { CalendarEventPreview } from './CalendarEventPreview';
import { DriveUploadPreview } from './DriveUploadPreview';

interface StagedActionCardProps {
  action: StagedActionIntent;
  onApprove: (actionId: string, ticket: string) => void;
  onReject: (actionId: string) => void;
  onRetry?: (actionId: string) => void;
  onUpdateParameters?: (actionId: string, updatedParams: Record<string, any>) => void;
  isProcessing?: boolean;
}

export const StagedActionCard: React.FC<StagedActionCardProps> = ({
  action,
  onApprove,
  onReject,
  onRetry,
  onUpdateParameters,
  isProcessing = false,
}) => {
  const getCardBorder = (status: CanonicalActionStatus) => {
    switch (status) {
      case 'STAGED':
        return 'border-amber-500/40 bg-[#161616]';
      case 'PENDING_EXECUTION':
        return 'border-neutral-500/40 bg-[#161616]';
      case 'EXECUTING':
        return 'border-blue-500/40 bg-[#161616]';
      case 'SUCCEEDED':
        return 'border-emerald-500/40 bg-emerald-950/10';
      case 'FAILED':
        return 'border-rose-500/40 bg-rose-950/10';
      case 'UNCERTAIN_NEEDS_RECONCILIATION':
        return 'border-indigo-500/40 bg-indigo-950/10';
      case 'MANUAL_REVIEW_REQUIRED':
        return 'border-purple-500/40 bg-purple-950/10';
    }
  };

  const getStatusBadge = (status: CanonicalActionStatus) => {
    switch (status) {
      case 'STAGED':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-amber-400 bg-amber-500/10 px-2 py-0.5 rounded border border-amber-500/30">
            <AlertTriangle className="w-3 h-3" />
            Requires Approval
          </span>
        );
      case 'PENDING_EXECUTION':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-neutral-300 bg-white/10 px-2 py-0.5 rounded border border-white/20">
            <Clock className="w-3 h-3 animate-pulse text-neutral-400" />
            Claiming Lease
          </span>
        );
      case 'EXECUTING':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-blue-400 bg-blue-500/10 px-2 py-0.5 rounded border border-blue-500/30">
            <Loader2 className="w-3 h-3 animate-spin text-blue-400" />
            Dispatching
          </span>
        );
      case 'SUCCEEDED':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-emerald-400 bg-emerald-500/10 px-2 py-0.5 rounded border border-emerald-500/30">
            <CheckCircle2 className="w-3 h-3 text-emerald-400" />
            Executed
          </span>
        );
      case 'FAILED':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-rose-400 bg-rose-500/10 px-2 py-0.5 rounded border border-rose-500/30">
            <XCircle className="w-3 h-3 text-rose-400" />
            Failed
          </span>
        );
      case 'UNCERTAIN_NEEDS_RECONCILIATION':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-indigo-400 bg-indigo-500/10 px-2 py-0.5 rounded border border-indigo-500/30">
            <RefreshCw className="w-3 h-3 animate-spin text-indigo-400" />
            Reconciling
          </span>
        );
      case 'MANUAL_REVIEW_REQUIRED':
        return (
          <span className="flex items-center gap-1 text-[11px] font-semibold text-purple-400 bg-purple-500/10 px-2 py-0.5 rounded border border-purple-500/30">
            <HelpCircle className="w-3 h-3 text-purple-400" />
            Manual Check
          </span>
        );
    }
  };

  return (
    <div className={`rounded-xl border p-4 shadow-lg my-3 space-y-3 transition-all ${getCardBorder(action.status)}`}>
      {/* Top Banner */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="text-[10px] uppercase font-bold tracking-wider text-neutral-400 bg-black/40 px-2 py-0.5 rounded border border-white/10 font-mono">
            {action.category} · {action.actionType.replace(/_/g, ' ')}
          </span>
          {getStatusBadge(action.status)}
        </div>
        {action.status === 'STAGED' && (
          <ActionCardTimer
            expiresAt={action.expiresAt}
            onExpire={() => {
              // Handled by state or UI
            }}
          />
        )}
      </div>

      {/* Summary Headline */}
      <div className="text-xs font-semibold text-white leading-snug">
        {action.summary}
      </div>

      {/* Specialized Previews based on category */}
      {action.category === 'GMAIL' && (
        <GmailDraftPreview
          parameters={action.parameters}
          truthLockGrounded={action.truthLockGrounded}
          onUpdateDraft={(updated) => onUpdateParameters?.(action.actionId, { ...action.parameters, ...updated })}
          disabled={action.status !== 'STAGED'}
        />
      )}

      {action.category === 'CALENDAR' && (
        <CalendarEventPreview parameters={action.parameters} />
      )}

      {action.category === 'DRIVE' && (
        <DriveUploadPreview
          parameters={action.parameters}
          disabled={action.status !== 'STAGED'}
        />
      )}

      {/* Truth-Lock Badge */}
      <div className="flex items-center justify-between text-[11px] pt-1 border-t border-white/10">
        <div className="flex items-center gap-1.5">
          <ShieldCheck className={`w-3.5 h-3.5 ${action.truthLockGrounded ? 'text-emerald-400' : 'text-amber-400'}`} />
          <span className={action.truthLockGrounded ? 'text-emerald-300 font-medium' : 'text-amber-300'}>
            {action.truthLockGrounded
              ? 'Grounded in Master Profile Evidence'
              : 'Contains unverified or ungrounded details'}
          </span>
        </div>
        <span className="font-mono text-[10px] text-neutral-500">ID: {action.actionId.slice(0, 10)}...</span>
      </div>

      {/* Execution Feedback Banners */}
      {action.status === 'EXECUTING' && (
        <div className="p-2.5 rounded bg-blue-500/10 border border-blue-500/30 text-blue-300 text-xs flex items-center gap-2">
          <Loader2 className="w-4 h-4 animate-spin text-blue-400 shrink-0" />
          <span>Dispatching mutation to external provider with atomic fencing lease...</span>
        </div>
      )}

      {action.status === 'SUCCEEDED' && (
        <div className="p-2.5 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-xs flex items-center justify-between">
          <div className="flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
            <span>Operation successfully confirmed by provider.</span>
          </div>
          {action.externalLink && (
            <a
              href={action.externalLink}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald-400 hover:text-emerald-300 underline"
            >
              <span>View</span>
              <ExternalLink className="w-3 h-3" />
            </a>
          )}
        </div>
      )}

      {action.status === 'FAILED' && (
        <div className="p-2.5 rounded bg-rose-500/10 border border-rose-500/30 text-rose-300 text-xs flex items-center justify-between">
          <div className="flex items-center gap-2">
            <XCircle className="w-4 h-4 text-rose-400 shrink-0" />
            <span>{action.failureReason || 'Operation failed or ticket expired.'}</span>
          </div>
          {action.safeToRetry && onRetry && (
            <button
              type="button"
              onClick={() => onRetry(action.actionId)}
              className="inline-flex items-center gap-1 px-2 py-1 rounded bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 text-[11px] font-semibold transition-colors"
            >
              <RotateCcw className="w-3 h-3" />
              <span>Retry</span>
            </button>
          )}
        </div>
      )}

      {action.status === 'UNCERTAIN_NEEDS_RECONCILIATION' && (
        <div className="p-2.5 rounded bg-indigo-500/10 border border-indigo-500/30 text-indigo-300 text-xs space-y-1">
          <div className="flex items-center gap-2 font-semibold">
            <RefreshCw className="w-4 h-4 animate-spin text-indigo-400 shrink-0" />
            <span>Verifying status with external provider...</span>
          </div>
          <p className="text-[11px] text-indigo-200/80 leading-relaxed">
            Network response was interrupted after dispatch. Automated background reconciler is checking provider existence to prevent duplicate execution.
          </p>
        </div>
      )}

      {action.status === 'MANUAL_REVIEW_REQUIRED' && (
        <div className="p-2.5 rounded bg-purple-500/10 border border-purple-500/30 text-purple-300 text-xs space-y-1">
          <div className="flex items-center gap-2 font-semibold">
            <HelpCircle className="w-4 h-4 text-purple-400 shrink-0" />
            <span>Provider Status Unconfirmed</span>
          </div>
          <p className="text-[11px] text-purple-200/80 leading-relaxed">
            Could not automatically confirm whether the external action was applied. Please verify your Google Workspace directly before attempting again.
          </p>
        </div>
      )}

      {/* Approval Buttons for STAGED State */}
      {action.status === 'STAGED' && (
        <div className="flex items-center justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={() => onReject(action.actionId)}
            disabled={isProcessing}
            className="px-3 py-1.5 rounded-lg bg-[#262626] hover:bg-[#333333] border border-white/10 text-xs font-medium text-neutral-300 hover:text-white transition-colors disabled:opacity-50"
          >
            Dismiss / Reject
          </button>
          <button
            type="button"
            onClick={() => onApprove(action.actionId, action.approvalTicket)}
            disabled={isProcessing}
            className="flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-black text-xs font-bold transition-all shadow-sm hover:shadow-emerald-500/20 disabled:opacity-50 cursor-pointer"
          >
            {isProcessing ? <Loader2 className="w-3.5 h-3.5 animate-spin text-black" /> : null}
            <span>⚡ Approve &amp; Execute</span>
          </button>
        </div>
      )}
    </div>
  );
};
