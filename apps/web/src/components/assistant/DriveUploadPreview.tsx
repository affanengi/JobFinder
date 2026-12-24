import React from 'react';
import { HardDrive, FileText, Lock, FolderPlus, ExternalLink } from 'lucide-react';

interface DriveUploadPreviewProps {
  parameters: {
    file_name?: string;
    file_size?: string;
    mime_type?: string;
    target_folder?: string;
    action_type?: string;
  };
  onLaunchPicker?: () => void;
  disabled?: boolean;
}

export const DriveUploadPreview: React.FC<DriveUploadPreviewProps> = ({
  parameters,
  onLaunchPicker,
  disabled = false,
}) => {
  return (
    <div className="space-y-2.5 rounded-lg bg-black/40 border border-white/10 p-3 text-xs">
      <div className="flex items-center justify-between border-b border-white/10 pb-2">
        <div className="flex items-center gap-1.5 text-neutral-300 font-medium">
          <HardDrive className="w-3.5 h-3.5 text-emerald-400" />
          <span>Google Drive File Upload Preview</span>
        </div>
        <span className="flex items-center gap-1 text-[10px] text-neutral-400 bg-white/5 px-2 py-0.5 rounded border border-white/10">
          <Lock className="w-2.5 h-2.5 text-emerald-400" />
          drive.file scope
        </span>
      </div>

      <div className="space-y-2">
        <div className="flex items-center gap-2 p-2 rounded bg-[#161616] border border-white/10">
          <FileText className="w-5 h-5 text-emerald-400 shrink-0" />
          <div className="min-w-0 flex-1">
            <div className="text-white font-medium truncate">{parameters.file_name || 'Tailored_Resume_v4.pdf'}</div>
            <div className="text-[11px] text-neutral-400 flex items-center gap-2">
              <span>{parameters.file_size || '142 KB'}</span>
              <span>·</span>
              <span className="font-mono text-[10px] text-neutral-500">
                {parameters.mime_type || 'application/pdf'}
              </span>
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5 text-[11px] text-neutral-300">
          <FolderPlus className="w-3.5 h-3.5 text-neutral-400" />
          <span className="text-neutral-400">Target Folder:</span>
          <span className="font-mono text-white bg-white/10 px-1.5 py-0.5 rounded">
            {parameters.target_folder || 'JobFinder AI / Archive'}
          </span>
        </div>
      </div>

      {/* Scope Transparency Notice */}
      <div className="p-2 rounded bg-blue-500/10 border border-blue-500/20 text-blue-300 text-[11px] leading-relaxed">
        <span className="font-semibold">Privacy Boundary: </span>
        JobFinder strictly uses the restricted <code className="font-mono text-[10px] bg-blue-500/20 px-1 rounded">drive.file</code> scope. The assistant can only read or modify files it creates or files you explicitly pick.
      </div>

      {onLaunchPicker && !disabled && (
        <div className="pt-1">
          <button
            type="button"
            onClick={onLaunchPicker}
            className="w-full flex items-center justify-center gap-1.5 py-1.5 px-3 rounded-md bg-[#222222] hover:bg-[#2A2A2A] border border-white/20 text-[11px] text-white font-medium transition-colors"
          >
            <ExternalLink className="w-3 h-3 text-neutral-400" />
            <span>Select Different File via Google Picker</span>
          </button>
        </div>
      )}
    </div>
  );
};
