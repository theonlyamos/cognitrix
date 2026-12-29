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

function readContentTypeHeader(headers: unknown): string {
  if (!headers || typeof headers !== 'object') return '';
  const maybeGet = (headers as { get?: unknown }).get;
  if (typeof maybeGet === 'function') {
    const val = (maybeGet as (name: string) => unknown).call(headers, 'content-type');
    if (typeof val === 'string') return val;
  }
  const record = headers as Record<string, unknown>;
  if (typeof record['content-type'] === 'string') return record['content-type'];
  if (typeof record['Content-Type'] === 'string') return record['Content-Type'];
  return '';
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

  const blobMime = normalizeMime(blob.type);
  const headerMime = normalizeMime(readContentTypeHeader(response.headers));
  const mime =
    blobMime && blobMime !== 'application/octet-stream'
      ? blobMime
      : headerMime || blobMime;
  if (!ALLOWED_EXTERNAL_IMAGE_MIMES.has(mime)) {
    throw new Error(`Unsupported external image MIME type: ${mime || 'unknown'}`);
  }

  if (signal?.aborted) {
    throw new DOMException('Aborted', 'AbortError');
  }

  const safeBlob = blob.type === mime ? blob : new Blob([blob], { type: mime });
  return URL.createObjectURL(safeBlob);
}
