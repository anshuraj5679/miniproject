let lastWakeAt = 0

/**
 * Fire-and-forget request that starts waking a sleeping backend (free Render instances take
 * about a minute) while the user is still choosing a photo. At most once a minute.
 */
export function wakeBackend(): void {
  if (typeof window === 'undefined') return
  const now = Date.now()
  if (now - lastWakeAt < 60_000) return
  lastWakeAt = now
  void fetch('/api/health', { cache: 'no-store' }).catch(() => undefined)
}
