import React from 'react';

/**
 * Neutral dark-mode skeleton shown while lazy route chunks load.
 * Matches the app shell palette so route transitions never flash white.
 */
export const PageSkeleton: React.FC = () => (
  <div
    className="animate-pulse space-y-6 py-2"
    role="status"
    aria-label="Loading page"
  >
    <div className="space-y-2">
      <div className="h-7 w-48 rounded-lg bg-[#1A1A1A]" />
      <div className="h-4 w-72 rounded-md bg-[#161616]" />
    </div>
    <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
      <div className="h-28 rounded-xl bg-[#161616] border border-white/5" />
      <div className="h-28 rounded-xl bg-[#161616] border border-white/5" />
      <div className="h-28 rounded-xl bg-[#161616] border border-white/5" />
    </div>
    <div className="h-64 rounded-xl bg-[#161616] border border-white/5" />
  </div>
);
