import { NextResponse } from 'next/server'

import { backendPublicApiFetch } from '@/lib/backend-api'

export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'
export const maxDuration = 60

/**
 * Wakes the backend. The free Render instance sleeps after 15 idle minutes and takes about a
 * minute to start, which made the first scan time out (504). The scan and merchant screens call
 * this when they open, so the backend is usually awake by the time a photo has been chosen.
 */
export async function GET() {
  try {
    await backendPublicApiFetch<{ status: string }>('/health', { method: 'GET' }, 55000)
    return NextResponse.json({ backend: 'ok' })
  } catch {
    return NextResponse.json({ backend: 'unavailable' }, { status: 503 })
  }
}
