import React, { useState } from 'react';
import { Mail, Edit3, Eye, ShieldCheck, User } from 'lucide-react';
import { MarkdownRenderer } from './MarkdownRenderer';

interface GmailDraftPreviewProps {
  parameters: {
    to_email?: string;
    subject?: string;
    body_html?: string;
    thread_id?: string;
  };
  truthLockGrounded?: boolean;
  onUpdateDraft?: (updated: { subject?: string; body_html?: string }) => void;
  disabled?: boolean;
}

export const GmailDraftPreview: React.FC<GmailDraftPreviewProps> = ({
  parameters,
  truthLockGrounded = true,
  onUpdateDraft,
  disabled = false,
}) => {
  const [isEditing, setIsEditing] = useState(false);
  const [subject, setSubject] = useState(parameters.subject || '');
  const [body, setBody] = useState(parameters.body_html || '');

  const handleSave = () => {
    setIsEditing(false);
    onUpdateDraft?.({ subject, body_html: body });
  };

  return (
    <div className="space-y-2.5 rounded-lg bg-black/40 border border-white/10 p-3 text-xs">
      <div className="flex items-center justify-between border-b border-white/10 pb-2">
        <div className="flex items-center gap-1.5 text-neutral-300 font-medium">
          <Mail className="w-3.5 h-3.5 text-amber-400" />
          <span>In-App Gmail Draft Preview</span>
        </div>
        {!disabled && (
          <button
            type="button"
            onClick={() => {
              if (isEditing) {
                handleSave();
              } else {
                setIsEditing(true);
              }
            }}
            className="flex items-center gap-1 text-[11px] text-neutral-400 hover:text-white transition-colors"
          >
            {isEditing ? (
              <>
                <Eye className="w-3 h-3 text-emerald-400" />
                <span className="text-emerald-400 font-medium">Done Editing</span>
              </>
            ) : (
              <>
                <Edit3 className="w-3 h-3" />
                <span>Edit Draft</span>
              </>
            )}
          </button>
        )}
      </div>

      <div className="space-y-1.5">
        <div className="flex items-center gap-1.5 text-neutral-400 text-[11px]">
          <span className="font-semibold text-neutral-300">To:</span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-white/10 text-white font-mono">
            <User className="w-2.5 h-2.5 text-neutral-400" />
            {parameters.to_email || 'recipient@company.com'}
          </span>
        </div>

        <div>
          <span className="font-semibold text-neutral-300 text-[11px]">Subject: </span>
          {isEditing ? (
            <input
              type="text"
              value={subject}
              onChange={(e) => setSubject(e.target.value)}
              className="mt-1 w-full px-2 py-1 bg-[#1F1F1F] border border-white/20 rounded text-xs text-white focus:outline-none focus:border-emerald-500"
            />
          ) : (
            <span className="text-white font-medium">{subject}</span>
          )}
        </div>
      </div>

      <div className="mt-2 pt-2 border-t border-white/10">
        <span className="text-[11px] font-semibold text-neutral-400 uppercase tracking-wider block mb-1">
          Message Body:
        </span>
        {isEditing ? (
          <textarea
            rows={5}
            value={body}
            onChange={(e) => setBody(e.target.value)}
            className="w-full px-2.5 py-1.5 bg-[#1F1F1F] border border-white/20 rounded-md text-xs text-white focus:outline-none focus:border-emerald-500 font-mono resize-y"
          />
        ) : (
          <div className="p-2.5 rounded bg-[#161616] border border-white/10 max-h-48 overflow-y-auto">
            <MarkdownRenderer content={body} />
          </div>
        )}
      </div>

      <div className="flex items-center justify-between pt-1 text-[11px] text-neutral-400">
        <span className="flex items-center gap-1">
          <ShieldCheck className={`w-3 h-3 ${truthLockGrounded ? 'text-emerald-400' : 'text-amber-400'}`} />
          {truthLockGrounded ? 'Truth-Lock: 100% profile grounded' : 'Truth-Lock: unverified claims flagged'}
        </span>
        <span className="text-neutral-500">Stored in-app · Send requires approval</span>
      </div>
    </div>
  );
};
