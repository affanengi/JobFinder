/**
 * Tracks per-user background applications sync state for the current browser session.
 * Prevents redundant POST /api/v1/applications/sync-from-saved calls on every revisit
 * while guaranteeing newly saved/unsaved jobs trigger a background re-sync.
 */

const syncedUids = new Set<string>();
const dirtyUids = new Set<string>();

export function hasApplicationsSyncedThisSession(userId: string): boolean {
  return syncedUids.has(userId) && !dirtyUids.has(userId);
}

export function markApplicationsSynced(userId: string): void {
  syncedUids.add(userId);
  dirtyUids.delete(userId);
}

export function markApplicationsSyncDirty(userId?: string): void {
  if (userId) {
    dirtyUids.add(userId);
  } else {
    syncedUids.clear();
  }
}

export function clearApplicationsSyncState(): void {
  syncedUids.clear();
  dirtyUids.clear();
}
