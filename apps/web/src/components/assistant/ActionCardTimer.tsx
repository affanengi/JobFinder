import React, { useState, useEffect } from 'react';
import { Clock } from 'lucide-react';

interface ActionCardTimerProps {
  expiresAt: string;
  onExpire?: () => void;
}

export const ActionCardTimer: React.FC<ActionCardTimerProps> = ({ expiresAt, onExpire }) => {
  const [secondsRemaining, setSecondsRemaining] = useState<number>(() => {
    const diff = Math.floor((new Date(expiresAt).getTime() - Date.now()) / 1000);
    return Math.max(0, diff);
  });

  useEffect(() => {
    const interval = setInterval(() => {
      const diff = Math.floor((new Date(expiresAt).getTime() - Date.now()) / 1000);
      if (diff <= 0) {
        setSecondsRemaining(0);
        clearInterval(interval);
        onExpire?.();
      } else {
        setSecondsRemaining(diff);
      }
    }, 1000);

    return () => clearInterval(interval);
  }, [expiresAt, onExpire]);

  const minutes = Math.floor(secondsRemaining / 60);
  const seconds = secondsRemaining % 60;
  const formattedTime = `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;

  const isExpired = secondsRemaining === 0;
  const isUrgent = secondsRemaining <= 30 && !isExpired;

  return (
    <div
      className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-mono border transition-colors ${
        isExpired
          ? 'bg-rose-500/10 border-rose-500/30 text-rose-400'
          : isUrgent
          ? 'bg-amber-500/10 border-amber-500/30 text-amber-300 animate-pulse'
          : 'bg-[#222222] border-white/10 text-neutral-300'
      }`}
      title={isExpired ? 'Approval ticket expired' : 'Approval window remaining'}
    >
      <Clock className="w-3 h-3 text-neutral-400" />
      <span>{isExpired ? 'Expired' : `Expires: ${formattedTime}`}</span>
    </div>
  );
};
