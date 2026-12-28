import { api } from '@/lib/api';

export const ALLOWED_EXTERNAL_IMAGE_MIMES: ReadonlySet<string> = new Set([
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
  'image/avif',
]);

function normalizeMime(raw: string | undefined): string {
  return (raw ?? '').split(';')[0].trim().toLowerCase();
}

/**
 * Fetch an opt-in external image through the same-origin POST proxy and return
 * an in-memory ``blob:`` object URL compatible with ``img-src 'self' data: blob:;``.
 * Callers MUST revoke the returned URL with ``URL.revokeObjectURL`` on URL
 * change or unmount.
 */
export async function fetchExternalImageBlobUrl(
  url: string,
  signal?: AbortSignal,
): Promise<string> {
  const response = await api.post<Blob>(
    '/media/external-image',
    { url },
    { responseType: 'blob', signal },
  );
  const blob = response.data;
  if (!(blob instanceof Blob)) {
    throw new Error('Invalid external image response');
  }

  const headerType =
    typeof response.headers?.['content-type'] === 'string'
      ? response.headers['content-type']
      : '';
  const mime = normalizeMime(blob.type) || normalizeMime(headerType);
  if (!ALLOWED_EXTERNAL_IMAGE_MIMES.has(mime)) {
    throw new Error(`Unsupported external image MIME type: ${mime || 'unknown'}`);
  }

  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }

  const safeBlob = blob.type === mime ? blob : new Blob([blob], { type: mime });
  return URL.createObjectURL(safeBlob);
}
