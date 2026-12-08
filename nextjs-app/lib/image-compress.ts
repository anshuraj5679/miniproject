/**
 * Shrink a bill photo in the browser before upload.
 *
 * Vercel rejects function requests over 4.5 MB with "413 Payload Too Large" before our code
 * runs, and phone photos are often 4-12 MB. Bills stay fully readable for OCR/AI at ~2200 px,
 * which usually lands well under 1.5 MB as JPEG.
 */

// Leave headroom under Vercel's 4.5 MB request limit for the other form fields (OCR text etc.).
export const MAX_UPLOAD_BYTES = 3.5 * 1024 * 1024
const MAX_DIMENSION = 2200
const SMALL_ENOUGH_BYTES = 1.5 * 1024 * 1024
const QUALITY_STEPS = [0.88, 0.8, 0.7, 0.6]

function canvasToBlob(canvas: HTMLCanvasElement, quality: number): Promise<Blob | null> {
  return new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', quality))
}

export async function compressImageForUpload(file: File): Promise<File> {
  if (typeof window === 'undefined' || !file.type.startsWith('image/')) return file
  if (file.size <= SMALL_ENOUGH_BYTES) return file

  let bitmap: ImageBitmap
  try {
    // 'from-image' applies the EXIF rotation, so portrait phone photos stay upright.
    bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
  } catch {
    return file // format the browser cannot decode (e.g. HEIC outside Safari): send as-is
  }

  try {
    const scale = Math.min(1, MAX_DIMENSION / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const context = canvas.getContext('2d')
    if (!context) return file
    // JPEG has no transparency: paint white first so transparent PNG areas do not turn black.
    context.fillStyle = '#ffffff'
    context.fillRect(0, 0, canvas.width, canvas.height)
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height)

    let best: Blob | null = null
    for (const quality of QUALITY_STEPS) {
      best = await canvasToBlob(canvas, quality)
      if (best && best.size <= MAX_UPLOAD_BYTES) break
    }
    if (!best || best.size >= file.size) return file

    const baseName = file.name.replace(/\.[^.]+$/, '') || 'bill'
    return new File([best], `${baseName}.jpg`, { type: 'image/jpeg', lastModified: Date.now() })
  } finally {
    bitmap.close()
  }
}

export function tooLargeMessage(file: File): string {
  const megabytes = (file.size / (1024 * 1024)).toFixed(1)
  return `This file is ${megabytes} MB, larger than the 3.5 MB upload limit. Please use a smaller photo or PDF.`
}
