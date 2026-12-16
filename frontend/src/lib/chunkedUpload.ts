import axios from 'axios';
import { api } from '@/lib/api';

function configuredApiBase(): string {
  const fromAxios = typeof api?.defaults?.baseURL === 'string' ? api.defaults.baseURL : '';
  return fromAxios || `${import.meta.env.VITE_BACKEND_URL ?? ''}/api/v1`;
}

export const STREAMING_THRESHOLD_BYTES = 2 * 1024 * 1024;
export const STREAMING_MAX_FILE_BYTES = 100 * 1024 * 1024;
export const STREAMING_MAX_TOTAL_BYTES = 100 * 1024 * 1024;
export const FALLBACK_MAX_FILE_BYTES = 10 * 1024 * 1024;
export const FALLBACK_MAX_TOTAL_BYTES = 25 * 1024 * 1024;
export const DEFAULT_CHUNK_BYTES = 1 * 1024 * 1024;

export interface UploadCapabilities {
  chunked_supported: boolean;
  transport: 'localhost' | 'tailscale' | 'remote';
  chunk_bytes: number;
  max_chunk_bytes: number;
  threshold_bytes: number;
  max_file_bytes: number;
  max_total_bytes: number;
  max_files: number;
  fallback_max_file_bytes: number;
  fallback_max_total_bytes: number;
}

export interface UploadSessionSummary {
  upload_id: string;
  filename: string;
  mime_type: string;
  total_bytes: number;
  chunk_size: number;
  total_chunks: number;
  received_chunks: number[];
  received_bytes: number;
  status: 'uploading' | 'completed' | 'claimed';
  sha256: string | null;
  expires_at: string;
}

export interface CompletedChunkedUpload {
  upload_id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  status: string;
}

export interface ChunkedUploadOptions {
  chunkSize?: number;
  signal?: AbortSignal;
  onProgress?: (sentBytes: number, totalBytes: number) => void;
  resumeUploadId?: string;
  maxChunkRetries?: number;
}

// ---------------------------------------------------------------------------
// Incremental SHA-256 (FIPS 180-4) — works in every browser context including
// plain HTTP Tailscale IPs (where crypto.subtle is unavailable) and streams
// large files without loading them completely into memory.
// ---------------------------------------------------------------------------

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export class IncrementalSha256 {
  private h = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  private block = new Uint8Array(64);
  private blockLen = 0;
  private totalBytes = 0;
  private w = new Uint32Array(64);

  update(data: Uint8Array): this {
    let offset = 0;
    this.totalBytes += data.length;
    if (this.blockLen > 0) {
      const take = Math.min(64 - this.blockLen, data.length);
      this.block.set(data.subarray(0, take), this.blockLen);
      this.blockLen += take;
      offset += take;
      if (this.blockLen === 64) {
        this.compress(this.block, 0);
        this.blockLen = 0;
      }
    }
    while (offset + 64 <= data.length) {
      this.compress(data, offset);
      offset += 64;
    }
    if (offset < data.length) {
      this.block.set(data.subarray(offset), 0);
      this.blockLen = data.length - offset;
    }
    return this;
  }

  private compress(buf: Uint8Array, offset: number): void {
    const w = this.w;
    for (let i = 0; i < 16; i++) {
      const j = offset + i * 4;
      w[i] = ((buf[j] << 24) | (buf[j + 1] << 16) | (buf[j + 2] << 8) | buf[j + 3]) >>> 0;
    }
    for (let i = 16; i < 64; i++) {
      const s0 = (((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3)) >>> 0;
      const s1 = (((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10)) >>> 0;
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = this.h[0];
    let b = this.h[1];
    let c = this.h[2];
    let d = this.h[3];
    let e = this.h[4];
    let f = this.h[5];
    let g = this.h[6];
    let h = this.h[7];
    for (let i = 0; i < 64; i++) {
      const S1 = (((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7))) >>> 0;
      const ch = ((e & f) ^ (~e & g)) >>> 0;
      const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
      const S0 = (((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10))) >>> 0;
      const maj = ((a & b) ^ (a & c) ^ (b & c)) >>> 0;
      const temp2 = (S0 + maj) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    this.h[0] = (this.h[0] + a) >>> 0;
    this.h[1] = (this.h[1] + b) >>> 0;
    this.h[2] = (this.h[2] + c) >>> 0;
    this.h[3] = (this.h[3] + d) >>> 0;
    this.h[4] = (this.h[4] + e) >>> 0;
    this.h[5] = (this.h[5] + f) >>> 0;
    this.h[6] = (this.h[6] + g) >>> 0;
    this.h[7] = (this.h[7] + h) >>> 0;
  }

  digestHex(): string {
    const bitLenHi = Math.floor(this.totalBytes / 0x20000000);
    const bitLenLo = (this.totalBytes * 8) >>> 0;
    const padLen = this.blockLen < 56 ? 56 - this.blockLen : 120 - this.blockLen;
    const pad = new Uint8Array(padLen + 8);
    pad[0] = 0x80;
    const view = new DataView(pad.buffer);
    view.setUint32(padLen, bitLenHi, false);
    view.setUint32(padLen + 4, bitLenLo, false);
    this.update(pad);
    let out = '';
    for (let i = 0; i < 8; i++) {
      out += this.h[i].toString(16).padStart(8, '0');
    }
    return out;
  }
}

export async function sha256Hex(data: Uint8Array): Promise<string> {
  if (typeof globalThis.crypto?.subtle?.digest === 'function') {
    try {
      const copy = new Uint8Array(data.byteLength);
      copy.set(data);
      const digest = await globalThis.crypto.subtle.digest('SHA-256', copy.buffer);
      return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
    } catch {
      /* fall through to pure JS implementation */
    }
  }
  return new IncrementalSha256().update(data).digestHex();
}

// ---------------------------------------------------------------------------
// Host / transport detection
// ---------------------------------------------------------------------------

function parseIpv4(host: string): number[] | null {
  const parts = host.split('.');
  if (parts.length !== 4) return null;
  const nums: number[] = [];
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const n = Number(part);
    if (n < 0 || n > 255) return null;
    nums.push(n);
  }
  return nums;
}

/** True when ``hostname`` is localhost/loopback or a Tailscale address (MagicDNS, 100.64.0.0/10, fd7a:115c:a1e0::/48). */
export function isLocalOrTailscaleHost(hostname: string): boolean {
  const clean = (hostname || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!clean) return false;
  if (clean === 'localhost' || clean.endsWith('.localhost') || clean === '::1') return true;
  if (clean.endsWith('.ts.net')) return true;
  if (clean.startsWith('fd7a:115c:a1e0:')) return true;
  const v4 = parseIpv4(clean);
  if (v4) {
    if (v4[0] === 127) return true;
    if (v4[0] === 100 && v4[1] >= 64 && v4[1] <= 127) return true;
  }
  return false;
}

/** True when the configured API backend resolves to localhost or a Tailscale address. */
export function isBackendLocalOrTailscale(
  apiBase: string = configuredApiBase(),
  pageOrigin: string = typeof window !== 'undefined' ? window.location.origin : '',
): boolean {
  try {
    const resolved = new URL(apiBase, pageOrigin || 'http://invalid.local');
    return isLocalOrTailscaleHost(resolved.hostname);
  } catch {
    return false;
  }
}

const REMOTE_CAPABILITIES: UploadCapabilities = {
  chunked_supported: false,
  transport: 'remote',
  chunk_bytes: DEFAULT_CHUNK_BYTES,
  max_chunk_bytes: 4 * 1024 * 1024,
  threshold_bytes: STREAMING_THRESHOLD_BYTES,
  max_file_bytes: FALLBACK_MAX_FILE_BYTES,
  max_total_bytes: FALLBACK_MAX_TOTAL_BYTES,
  max_files: 20,
  fallback_max_file_bytes: FALLBACK_MAX_FILE_BYTES,
  fallback_max_total_bytes: FALLBACK_MAX_TOTAL_BYTES,
};

let cachedCapabilities: { origin: string; value: UploadCapabilities } | null = null;

export function resetUploadCapabilitiesCache(): void {
  cachedCapabilities = null;
}

export async function getUploadCapabilities(force = false): Promise<UploadCapabilities> {
  const origin = typeof window !== 'undefined' ? window.location.origin : '';
  if (!isBackendLocalOrTailscale(configuredApiBase(), origin)) {
    return REMOTE_CAPABILITIES;
  }
  if (!force && cachedCapabilities && cachedCapabilities.origin === origin) {
    return cachedCapabilities.value;
  }
  try {
    const res = await api.get<UploadCapabilities>('/uploads/capabilities');
    const data = res?.data;
    if (data && typeof data.chunked_supported === 'boolean') {
      cachedCapabilities = { origin, value: data };
      return data;
    }
  } catch {
    /* server unreachable or doesn't expose chunked uploads: fall back cleanly */
  }
  return REMOTE_CAPABILITIES;
}

async function readBlobBytes(blob: Blob): Promise<Uint8Array> {
  if (typeof blob.arrayBuffer === 'function') {
    return new Uint8Array(await blob.arrayBuffer());
  }
  return await new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error || new Error('Could not read file slice.'));
    reader.readAsArrayBuffer(blob);
  });
}

function isRetryableChunkError(err: unknown): boolean {
  if (axios.isAxiosError(err)) {
    if (!err.response) return true;
    return err.response.status >= 500 || err.response.status === 429 || err.response.status === 408;
  }
  return false;
}

function isUnsupportedTransportError(err: unknown): boolean {
  if (axios.isAxiosError(err) && err.response) {
    return err.response.status === 403 || err.response.status === 404;
  }
  const status = (err as { response?: { status?: number } })?.response?.status;
  return status === 403 || status === 404;
}

/** Stream one file in verified binary chunks (with chunk-level resume and SHA-256 verification). */
export async function uploadFileChunked(
  file: File,
  options: ChunkedUploadOptions = {},
): Promise<CompletedChunkedUpload> {
  const {
    chunkSize = DEFAULT_CHUNK_BYTES,
    signal,
    onProgress,
    resumeUploadId,
    maxChunkRetries = 2,
  } = options;

  let session: UploadSessionSummary;
  let createdFresh = false;
  if (resumeUploadId) {
    session = (await api.get<UploadSessionSummary>(`/uploads/sessions/${encodeURIComponent(resumeUploadId)}`, { signal })).data;
  } else {
    session = (await api.post<UploadSessionSummary>('/uploads/sessions', {
      filename: file.name || 'file',
      mime_type: file.type || 'application/octet-stream',
      total_bytes: file.size,
      chunk_size: chunkSize,
    }, { signal })).data;
    createdFresh = true;
  }

  const received = new Set<number>(session.received_chunks ?? []);
  const effectiveChunkSize = session.chunk_size || chunkSize;
  const totalChunks = session.total_chunks;
  const wholeHasher = new IncrementalSha256();
  let sentBytes = session.received_bytes ?? 0;

  try {
    for (let index = 0; index < totalChunks; index++) {
      if (signal?.aborted) {
        throw new DOMException('Upload aborted', 'AbortError');
      }
      const start = index * effectiveChunkSize;
      const end = Math.min(file.size, start + effectiveChunkSize);
      const bytes = await readBlobBytes(file.slice(start, end));
      wholeHasher.update(bytes);

      if (received.has(index)) {
        continue;
      }

      const chunkDigest = await sha256Hex(bytes);
      let attempt = 0;
      while (true) {
        try {
          await api.put(
            `/uploads/sessions/${encodeURIComponent(session.upload_id)}/chunks/${index}`,
            bytes,
            {
              headers: {
                'Content-Type': 'application/octet-stream',
                'X-Chunk-SHA256': chunkDigest,
              },
              signal,
              timeout: 120_000,
            },
          );
          received.add(index);
          sentBytes += bytes.byteLength;
          onProgress?.(Math.min(sentBytes, file.size), file.size);
          break;
        } catch (err) {
          if (signal?.aborted || attempt >= maxChunkRetries || !isRetryableChunkError(err)) {
            throw err;
          }
          attempt += 1;
          try {
            const refreshed = (await api.get<UploadSessionSummary>(
              `/uploads/sessions/${encodeURIComponent(session.upload_id)}`,
              { signal },
            )).data;
            if (refreshed.received_chunks?.includes(index)) {
              received.add(index);
              sentBytes = refreshed.received_bytes;
              onProgress?.(Math.min(sentBytes, file.size), file.size);
              break;
            }
          } catch {
            /* retry PUT directly */
          }
        }
      }
    }

    const wholeDigest = wholeHasher.digestHex();
    const completed = (await api.post<CompletedChunkedUpload>(
      `/uploads/sessions/${encodeURIComponent(session.upload_id)}/complete`,
      { sha256: wholeDigest },
      { signal, timeout: 120_000 },
    )).data;
    onProgress?.(file.size, file.size);
    return completed;
  } catch (err) {
    if (createdFresh) {
      void api.delete(`/uploads/sessions/${encodeURIComponent(session.upload_id)}`).catch(() => {});
    }
    throw err;
  }
}

export type ChatUploadResult =
  | { mode: 'chunked'; uploadIds: string[] }
  | { mode: 'multipart' };

/** Upload chat attachments via resumable chunked streaming when the backend is on
 *  localhost or Tailscale and the payload exceeds the streaming threshold; fall
 *  back to standard multipart FormData otherwise. */
export async function uploadAttachmentsForChat(
  files: File[],
  options: {
    signal?: AbortSignal;
    onProgress?: (sentBytes: number, totalBytes: number) => void;
    thresholdBytes?: number;
  } = {},
): Promise<ChatUploadResult> {
  if (!files.length) return { mode: 'multipart' };
  const totalBytes = files.reduce((sum, f) => sum + f.size, 0);
  const maxFile = files.reduce((max, f) => Math.max(max, f.size), 0);
  const fitsFallback = maxFile <= FALLBACK_MAX_FILE_BYTES && totalBytes <= FALLBACK_MAX_TOTAL_BYTES;

  if (!isBackendLocalOrTailscale()) {
    return { mode: 'multipart' };
  }

  const threshold = options.thresholdBytes ?? STREAMING_THRESHOLD_BYTES;
  if (maxFile <= threshold && totalBytes <= threshold) {
    return { mode: 'multipart' };
  }

  const caps = await getUploadCapabilities();
  if (!caps.chunked_supported) {
    if (fitsFallback) return { mode: 'multipart' };
    throw new Error('Large streamed uploads are only available over localhost or Tailscale.');
  }

  const uploadIds: string[] = [];
  let completedBytes = 0;
  try {
    for (const file of files) {
      const res = await uploadFileChunked(file, {
        chunkSize: caps.chunk_bytes || DEFAULT_CHUNK_BYTES,
        signal: options.signal,
        onProgress: (sent) => {
          options.onProgress?.(Math.min(completedBytes + sent, totalBytes), totalBytes);
        },
      });
      completedBytes += file.size;
      uploadIds.push(res.upload_id);
    }
    return { mode: 'chunked', uploadIds };
  } catch (err) {
    for (const id of uploadIds) {
      void api.delete(`/uploads/sessions/${encodeURIComponent(id)}`).catch(() => {});
    }
    if (isUnsupportedTransportError(err) && fitsFallback) {
      return { mode: 'multipart' };
    }
    throw err;
  }
}
