import { NextRequest, NextResponse } from 'next/server'
import { BackendApiError, backendApiFetch, resolveRequestAuthToken, withQuery } from '@/lib/backend-api'

export const runtime = 'nodejs'
export const maxDuration = 60
const INGEST_TIMEOUT_MS = 50000
const DOCUMENT_FETCH_TIMEOUT_MS = 20000
const DEFAULT_OCR_MODE = 'hybrid'

// Image extraction runs several AI engines and takes 40-70s, longer than this function may
// run. Images therefore go through the backend's async job queue: wait briefly here, then
// hand the browser a jobId to poll via GET.
const ASYNC_INITIAL_WAIT_MS = 15000
const ASYNC_POLL_INTERVAL_MS = 2500
const STATUS_TIMEOUT_MS = 20000

interface IngestResponse {
  document_id: string
}

interface AsyncJobStatus {
  jobId: string
  status: string
  documentId?: string | null
  error?: string | null
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

/**
 * A slow or failed status check (the database is a long round trip away, and busy while the job
 * runs) does not mean the job failed: report it as still processing and let the caller poll again.
 */
async function fetchJobStatus(jobId: string, authToken: string): Promise<AsyncJobStatus> {
  try {
    return await backendApiFetch<AsyncJobStatus>(`/extraction-jobs/${jobId}`, { method: 'GET' }, STATUS_TIMEOUT_MS, authToken)
  } catch (error) {
    if (error instanceof BackendApiError && error.status >= 500) {
      return { jobId, status: 'processing' }
    }
    throw error
  }
}

function fetchDocument(documentId: string, consumerUserId: string, authToken: string) {
  return backendApiFetch<unknown>(
    withQuery(`/documents/${documentId}`, { user_id: consumerUserId }),
    { method: 'GET' },
    DOCUMENT_FETCH_TIMEOUT_MS,
    authToken
  )
}

/** Respond with the finished document, the failure, or "still processing" for a job. */
async function jobResponse(job: AsyncJobStatus, consumerUserId: string, authToken: string) {
  const status = String(job.status || '').toLowerCase()
  if (status === 'failed') {
    return NextResponse.json({ error: job.error || 'Bill extraction failed.' }, { status: 422 })
  }
  if (status !== 'completed' || !job.documentId) {
    return NextResponse.json({ pending: true, jobId: job.jobId, status: job.status }, { status: 202 })
  }
  const document = await fetchDocument(job.documentId, consumerUserId, authToken)
  return NextResponse.json({ document, jobId: job.jobId })
}

function errorResponse(error: unknown, fallback: string) {
  if (error instanceof BackendApiError) {
    const payloadDetail =
      typeof error.payload === 'object' &&
      error.payload &&
      'detail' in error.payload &&
      typeof (error.payload as { detail?: unknown }).detail === 'string'
        ? String((error.payload as { detail: string }).detail)
        : null
    const resolvedMessage =
      payloadDetail ||
      (typeof error.payload === 'string' ? error.payload : null) ||
      error.message
    return NextResponse.json({ error: resolvedMessage }, { status: error.status })
  }
  const message = error instanceof Error ? error.message : fallback
  return NextResponse.json({ error: message }, { status: 500 })
}

/** Poll an image upload started by POST: ?jobId=...&consumerUserId=... */
export async function GET(request: NextRequest) {
  try {
    const authToken = resolveRequestAuthToken(request)
    if (!authToken) {
      return NextResponse.json({ error: 'Unauthorized' }, { status: 401 })
    }
    const jobId = String(request.nextUrl.searchParams.get('jobId') || '').trim()
    const consumerUserId = String(request.nextUrl.searchParams.get('consumerUserId') || '').trim()
    if (!jobId || !consumerUserId) {
      return NextResponse.json({ error: 'jobId and consumerUserId are required' }, { status: 400 })
    }
    return await jobResponse(await fetchJobStatus(jobId, authToken), consumerUserId, authToken)
  } catch (error) {
    return errorResponse(error, 'Failed to check upload status')
  }
}

export async function POST(request: NextRequest) {
  try {
    const authToken = resolveRequestAuthToken(request)
    if (!authToken) {
      return NextResponse.json({ error: 'Unauthorized' }, { status: 401 })
    }

    const formData = await request.formData()
    const file = formData.get('file')
    const merchantUserId = String(formData.get('merchantUserId') || '').trim()
    const merchantName = String(formData.get('merchantName') || '').trim()
    const merchantCustomId = String(formData.get('merchantCustomId') || '').trim()
    const consumerUserId = String(formData.get('consumerUserId') || '').trim()
    const consumerCustomId = String(formData.get('consumerCustomId') || '').trim()
    const consumerName = String(formData.get('consumerName') || '').trim()
    const consumerEmail = String(formData.get('consumerEmail') || '').trim()
    const billId = String(formData.get('billId') || '').trim()
    const vendor = String(formData.get('vendor') || '').trim()
    const purchaseDate = String(formData.get('purchaseDate') || '').trim()
    const totalAmount = String(formData.get('totalAmount') || '').trim()
    const requestedOcrMode = String(formData.get('ocrMode') || '').trim().toLowerCase()

    if (!(file instanceof File)) {
      return NextResponse.json({ error: 'No file provided' }, { status: 400 })
    }
    if (!merchantUserId || !consumerUserId) {
      return NextResponse.json(
        { error: 'merchantUserId and consumerUserId are required' },
        { status: 400 }
      )
    }

    const lowered = file.name.toLowerCase()
    const isPdf = lowered.endsWith('.pdf') || file.type === 'application/pdf'
    const isImage =
      file.type.startsWith('image/') || /\.(png|jpe?g|webp|bmp|tiff?)$/.test(lowered)
    if (!isPdf && !isImage) {
      return NextResponse.json(
        { error: 'Only PDF and image files are supported.' },
        { status: 400 }
      )
    }

    const backendFormData = new FormData()
    backendFormData.append('file', file, file.name)
    backendFormData.append('user_id', consumerUserId)
    backendFormData.append('merchant_user_id', merchantUserId)
    if (merchantName) backendFormData.append('merchant_name', merchantName)
    if (merchantCustomId) backendFormData.append('merchant_custom_id', merchantCustomId)
    if (consumerCustomId) backendFormData.append('consumer_custom_id', consumerCustomId)
    if (consumerName) backendFormData.append('consumer_name', consumerName)
    if (consumerEmail) backendFormData.append('consumer_email', consumerEmail)
    if (billId) backendFormData.append('bill_id', billId)
    if (vendor) backendFormData.append('vendor', vendor)
    if (purchaseDate) backendFormData.append('document_date', purchaseDate)
    if (totalAmount) backendFormData.append('total_amount', totalAmount)
    backendFormData.append('ocr_mode', requestedOcrMode || DEFAULT_OCR_MODE)

    if (isImage && !isPdf) {
      let job: AsyncJobStatus | null = null
      try {
        job = await backendApiFetch<AsyncJobStatus>(
          '/extraction-jobs/image',
          { method: 'POST', body: backendFormData },
          INGEST_TIMEOUT_MS,
          authToken
        )
      } catch (error) {
        // Backend without the async job queue (disabled, or an older deployment): fall back
        // to synchronous image ingestion below, as /api/scan does.
        if (!(error instanceof BackendApiError) || ![404, 405, 501, 503].includes(error.status)) {
          throw error
        }
      }
      if (job) {
        const deadline = Date.now() + ASYNC_INITIAL_WAIT_MS
        let latest = await fetchJobStatus(job.jobId, authToken)
        while (Date.now() < deadline && !['completed', 'failed'].includes(String(latest.status || '').toLowerCase())) {
          await sleep(ASYNC_POLL_INTERVAL_MS)
          latest = await fetchJobStatus(job.jobId, authToken)
        }
        return await jobResponse(latest, consumerUserId, authToken)
      }
    }

    const ingest = await backendApiFetch<IngestResponse>(isPdf ? '/ingest/pdf' : '/ingest/image', {
      method: 'POST',
      body: backendFormData,
    }, INGEST_TIMEOUT_MS, authToken)

    const document = await fetchDocument(ingest.document_id, consumerUserId, authToken)
    return NextResponse.json({
      document,
      ingestion: ingest,
    })
  } catch (error) {
    return errorResponse(error, 'Failed to upload and assign bill')
  }
}
