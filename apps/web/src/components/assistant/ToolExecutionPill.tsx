import React, { useState } from 'react';
import { Search, Calendar, Mail, FileText, CheckCircle2, AlertCircle, Loader2, ChevronDown, ChevronRight } from 'lucide-react';
import { ToolActivityItem } from './types';

interface ToolExecutionPillProps {
  activity: ToolActivityItem;
}

export const ToolExecutionPill: React.FC<ToolExecutionPillProps> = ({ activity }) => {
  const [isExpanded, setIsExpanded] = useState(false);

  const getToolIcon = (name: string) => {
    const lower = name.toLowerCase();
    if (lower.includes('calendar') || lower.includes('event')) {
      return <Calendar className="w-3.5 h-3.5 text-blue-400" />;
    }
    if (lower.includes('email') || lower.includes('gmail') || lower.includes('outreach')) {
      return <Mail className="w-3.5 h-3.5 text-amber-400" />;
    }
    if (lower.includes('profile') || lower.includes('resume') || lower.includes('drive')) {
      return <FileText className="w-3.5 h-3.5 text-emerald-400" />;
    }
    return <Search className="w-3.5 h-3.5 text-purple-400" />;
  };

  const getStatusIcon = () => {
    switch (activity.status) {
      case 'running':
        return <Loader2 className="w-3 h-3 text-blue-400 animate-spin" />;
      case 'completed':
        return <CheckCircle2 className="w-3 h-3 text-emerald-400" />;
      case 'failed':
        return <AlertCircle className="w-3 h-3 text-rose-400" />;
    }
  };

  return (
    <div className="my-1.5 max-w-[95%]">
      <div
        onClick={() => activity.summary && setIsExpanded(!isExpanded)}
        className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[11px] font-mono border transition-all ${
          activity.status === 'running'
            ? 'bg-blue-500/10 border-blue-500/30 text-blue-300'
            : activity.status === 'completed'
            ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
            : 'bg-rose-500/10 border-rose-500/30 text-rose-300'
        } ${activity.summary ? 'cursor-pointer hover:border-white/30' : ''}`}
        title={activity.summary ? 'Click to toggle details' : undefined}
      >
        {getToolIcon(activity.toolName)}
        <span className="font-medium truncate max-w-[200px]">{activity.toolName}</span>
        {getStatusIcon()}
        {activity.summary && (
          <span className="ml-1 text-neutral-400">
            {isExpanded ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
          </span>
        )}
      </div>

      {isExpanded && activity.summary && (
        <div className="mt-1 p-2 rounded bg-black/40 border border-white/10 text-[11px] text-neutral-400 font-mono">
          {activity.summary}
        </div>
      )}
    </div>
  );
};
