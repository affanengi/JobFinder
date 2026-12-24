import React from 'react';
import { Calendar, Clock, AlertTriangle, Users, MapPin, Globe } from 'lucide-react';

interface CalendarEventPreviewProps {
  parameters: {
    summary?: string;
    start_time_iso?: string;
    end_time_iso?: string;
    attendees?: string[];
    description?: string;
    location?: string;
    has_conflict?: boolean;
    conflict_event_title?: string;
    conflict_event_time?: string;
    timezone?: string;
  };
}

export const CalendarEventPreview: React.FC<CalendarEventPreviewProps> = ({ parameters }) => {
  const formatTime = (isoString?: string) => {
    if (!isoString) return '--:--';
    try {
      const date = new Date(isoString);
      return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    } catch {
      return isoString;
    }
  };

  const formatDate = (isoString?: string) => {
    if (!isoString) return 'Date TBD';
    try {
      const date = new Date(isoString);
      return date.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
    } catch {
      return isoString;
    }
  };

  const startTimeStr = formatTime(parameters.start_time_iso);
  const endTimeStr = formatTime(parameters.end_time_iso);
  const dateStr = formatDate(parameters.start_time_iso);
  const tz = parameters.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';

  return (
    <div className="space-y-2.5 rounded-lg bg-black/40 border border-white/10 p-3 text-xs">
      <div className="flex items-center justify-between border-b border-white/10 pb-2">
        <div className="flex items-center gap-1.5 text-neutral-300 font-medium">
          <Calendar className="w-3.5 h-3.5 text-blue-400" />
          <span>Google Calendar Event Preview</span>
        </div>
        <span className="flex items-center gap-1 text-[11px] text-neutral-400">
          <Globe className="w-2.5 h-2.5" />
          {tz}
        </span>
      </div>

      {/* Conflict Warning Banner */}
      {parameters.has_conflict && (
        <div className="flex items-start gap-2 p-2 rounded bg-amber-500/10 border border-amber-500/30 text-amber-300 text-[11px]">
          <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
          <div>
            <span className="font-semibold">Schedule Conflict Detected: </span>
            <span>
              Overlaps with &apos;{parameters.conflict_event_title || 'Existing Calendar Meeting'}&apos;
              {parameters.conflict_event_time ? ` (${parameters.conflict_event_time})` : ''}.
            </span>
          </div>
        </div>
      )}

      {/* Event Details */}
      <div className="space-y-1.5">
        <div className="text-white font-semibold text-sm">
          {parameters.summary || 'Job Interview / Technical Discussion'}
        </div>

        <div className="flex items-center gap-2 text-neutral-300 text-[11px]">
          <Clock className="w-3 h-3 text-neutral-400" />
          <span>{dateStr}</span>
          <span className="text-neutral-500">·</span>
          <span>
            {startTimeStr} – {endTimeStr}
          </span>
        </div>

        {parameters.attendees && parameters.attendees.length > 0 && (
          <div className="flex items-start gap-1.5 pt-1 text-neutral-400 text-[11px]">
            <Users className="w-3 h-3 text-neutral-400 shrink-0 mt-0.5" />
            <div className="flex flex-wrap gap-1">
              {parameters.attendees.map((email, idx) => (
                <span key={idx} className="px-1.5 py-0.2 rounded bg-white/10 text-white font-mono text-[10px]">
                  {email}
                </span>
              ))}
            </div>
          </div>
        )}

        {parameters.location && (
          <div className="flex items-center gap-1.5 text-neutral-400 text-[11px]">
            <MapPin className="w-3 h-3 text-neutral-400" />
            <span>{parameters.location}</span>
          </div>
        )}
      </div>

      {/* Mini 3-Hour Visual Schedule Slot */}
      <div className="mt-2 pt-2 border-t border-white/10">
        <span className="text-[10px] uppercase font-semibold text-neutral-400 tracking-wider block mb-1.5">
          Schedule Context (Adjacent Slots):
        </span>
        <div className="space-y-1 bg-[#161616] p-2 rounded border border-white/10 text-[11px]">
          <div className="flex items-center justify-between text-neutral-400 py-0.5">
            <span className="font-mono text-[10px] text-neutral-500">Earlier</span>
            <span className="text-neutral-400 italic">Available / Free</span>
          </div>
          <div
            className={`flex items-center justify-between py-1 px-2 rounded border font-medium ${
              parameters.has_conflict
                ? 'bg-amber-500/15 border-amber-500/40 text-amber-300'
                : 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300'
            }`}
          >
            <span className="font-mono text-[10px]">{startTimeStr} - {endTimeStr}</span>
            <span className="truncate max-w-[150px]">{parameters.summary || 'Proposed Event'}</span>
          </div>
          <div className="flex items-center justify-between text-neutral-400 py-0.5">
            <span className="font-mono text-[10px] text-neutral-500">Later</span>
            <span className="text-neutral-400 italic">Available / Free</span>
          </div>
        </div>
      </div>
    </div>
  );
};
