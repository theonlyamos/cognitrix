import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  IncrementalSha256,
  getUploadCapabilities,
  isBackendLocalOrTailscale,
  isLocalOrTailscaleHost,
  resetUploadCapabilitiesCache,
  sha256Hex,
  uploadAttachmentsForChat,
  uploadFileChunked,
} from '@/lib/chunkedUpload';
import { attachmentLimitsForHost, checkFiles } from '@/lib/chatAttachments';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());
const apiDelete = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: {
    get: apiGet,
    post: apiPost,
    put: apiPut,
    delete: apiDelete,
    defaults: { baseURL: '/api/v1' },
  },
  API_BASE: '/api/v1',
}));

describe('SHA-256 helpers', () => {
  it('matches NIST FIPS 180-4 test vectors', async () => {
    expect(new IncrementalSha256().digestHex()).toBe(
      'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    );
    const abc = new TextEncoder().encode('abc');
    expect(new IncrementalSha256().update(abc).digestHex()).toBe(
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    );
    expect(await sha256Hex(abc)).toBe(
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    );
    // Incremental multi-chunk update matches single-shot update.
    const a = new TextEncoder().encode('hello ');
    const b = new TextEncoder().encode('streaming ');
    const c = new TextEncoder().encode('world!'.repeat(20));
    const combined = new Uint8Array(a.length + b.length + c.length);
    combined.set(a, 0);
    combined.set(b, a.length);
    combined.set(c, a.length + b.length);
    const inc = new IncrementalSha256().update(a).update(b).update(c).digestHex();
    expect(inc).toBe(await sha256Hex(combined));
  });
});

describe('localhost and Tailscale detection', () => {
  it('recognizes loopback and Tailscale addresses and rejects remote hosts', () => {
    expect(isLocalOrTailscaleHost('localhost')).toBe(true);
    expect(isLocalOrTailscaleHost('app.localhost')).toBe(true);
    expect(isLocalOrTailscaleHost('127.0.0.1')).toBe(true);
    expect(isLocalOrTailscaleHost('127.0.1.5')).toBe(true);
    expect(isLocalOrTailscaleHost('::1')).toBe(true);
    expect(isLocalOrTailscaleHost('[::1]')).toBe(true);
    expect(isLocalOrTailscaleHost('mybox.tail12345.ts.net')).toBe(true);
    expect(isLocalOrTailscaleHost('100.64.0.1')).toBe(true);
    expect(isLocalOrTailscaleHost('100.127.255.254')).toBe(true);
    expect(isLocalOrTailscaleHost('fd7a:115c:a1e0::1')).toBe(true);

    expect(isLocalOrTailscaleHost('100.63.255.255')).toBe(false);
    expect(isLocalOrTailscaleHost('100.128.0.1')).toBe(false);
    expect(isLocalOrTailscaleHost('cognitrix.example.com')).toBe(false);
    expect(isLocalOrTailscaleHost('192.168.1.25')).toBe(false);
  });

  it('resolves relative API_BASE against page origin and explicit backend URLs', () => {
    expect(isBackendLocalOrTailscale('/api/v1', 'http://localhost:8000')).toBe(true);
    expect(isBackendLocalOrTailscale('/api/v1', 'https://box.tail9.ts.net')).toBe(true);
    expect(isBackendLocalOrTailscale('/api/v1', 'https://app.example.com')).toBe(false);
    expect(isBackendLocalOrTailscale('http://100.80.1.5:8000/api/v1', 'https://app.example.com')).toBe(true);
  });
});

describe('chunked file upload client', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
    apiPut.mockReset();
    apiDelete.mockReset();
    resetUploadCapabilitiesCache();
  });

  it('streams chunks with per-chunk and whole-file SHA-256 and supports resume', async () => {
    const content = new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
    const file = new File([content], 'report.pdf', { type: 'application/pdf' });
    const wholeSha = await sha256Hex(content);
    const c0Sha = await sha256Hex(content.subarray(0, 4));
    const c1Sha = await sha256Hex(content.subarray(4, 8));
    const c2Sha = await sha256Hex(content.subarray(8, 10));

    apiPost
      .mockResolvedValueOnce({
        data: {
          upload_id: 'a'.repeat(32),
          filename: 'report.pdf',
          mime_type: 'application/pdf',
          total_bytes: 10,
          chunk_size: 4,
          total_chunks: 3,
          received_chunks: [],
          received_bytes: 0,
          status: 'uploading',
          sha256: null,
          expires_at: '2026-12-16T15:00:00Z',
        },
      })
      .mockResolvedValueOnce({
        data: {
          upload_id: 'a'.repeat(32),
          filename: 'report.pdf',
          mime_type: 'application/pdf',
          size_bytes: 10,
          sha256: wholeSha,
          status: 'completed',
        },
      });
    apiPut.mockResolvedValue({ data: { ok: true } });

    const progress: Array<[number, number]> = [];
    const done = await uploadFileChunked(file, {
      chunkSize: 4,
      onProgress: (sent, total) => progress.push([sent, total]),
    });

    expect(done.upload_id).toBe('a'.repeat(32));
    expect(apiPut).toHaveBeenCalledTimes(3);
    expect(apiPut.mock.calls[0][0]).toBe(`/uploads/sessions/${'a'.repeat(32)}/chunks/0`);
    expect(apiPut.mock.calls[0][2].headers['X-Chunk-SHA256']).toBe(c0Sha);
    expect(apiPut.mock.calls[1][2].headers['X-Chunk-SHA256']).toBe(c1Sha);
    expect(apiPut.mock.calls[2][2].headers['X-Chunk-SHA256']).toBe(c2Sha);
    expect(apiPost).toHaveBeenLastCalledWith(
      `/uploads/sessions/${'a'.repeat(32)}/complete`,
      { sha256: wholeSha },
      expect.any(Object),
    );
    expect(progress[progress.length - 1]).toEqual([10, 10]);

    // Resume skips already-received chunks [0, 1] and sends only chunk 2.
    apiGet.mockResolvedValueOnce({
      data: {
        upload_id: 'b'.repeat(32),
        filename: 'report.pdf',
        mime_type: 'application/pdf',
        total_bytes: 10,
        chunk_size: 4,
        total_chunks: 3,
        received_chunks: [0, 1],
        received_bytes: 8,
        status: 'uploading',
        sha256: null,
        expires_at: '2026-12-16T15:00:00Z',
      },
    });
    apiPost.mockResolvedValueOnce({
      data: {
        upload_id: 'b'.repeat(32),
        filename: 'report.pdf',
        mime_type: 'application/pdf',
        size_bytes: 10,
        sha256: wholeSha,
        status: 'completed',
      },
    });
    apiPut.mockClear();

    await uploadFileChunked(file, { chunkSize: 4, resumeUploadId: 'b'.repeat(32) });
    expect(apiPut).toHaveBeenCalledTimes(1);
    expect(apiPut.mock.calls[0][0]).toBe(`/uploads/sessions/${'b'.repeat(32)}/chunks/2`);
  });

  it('uses chunked upload for large files on localhost and falls back to multipart otherwise', async () => {
    const bigData = new Uint8Array(64).fill(7);
    const bigFile = new File([bigData], 'dataset.csv', { type: 'text/csv' });
    const wholeSha = await sha256Hex(bigData);

    // 1. Small file below threshold stays multipart without probing capabilities.
    const smallResult = await uploadAttachmentsForChat([bigFile], { thresholdBytes: 1024 });
    expect(smallResult).toEqual({ mode: 'multipart' });
    expect(apiGet).not.toHaveBeenCalled();

    // 2. Large file on localhost uses chunked upload when server supports it.
    apiGet.mockResolvedValueOnce({
      data: {
        chunked_supported: true,
        transport: 'localhost',
        chunk_bytes: 32,
        max_chunk_bytes: 4 * 1024 * 1024,
        threshold_bytes: 16,
        max_file_bytes: 100 * 1024 * 1024,
        max_total_bytes: 100 * 1024 * 1024,
        max_files: 20,
        fallback_max_file_bytes: 10 * 1024 * 1024,
        fallback_max_total_bytes: 25 * 1024 * 1024,
      },
    });
    apiPost
      .mockResolvedValueOnce({
        data: {
          upload_id: 'c'.repeat(32),
          filename: 'dataset.csv',
          mime_type: 'text/csv',
          total_bytes: 64,
          chunk_size: 32,
          total_chunks: 2,
          received_chunks: [],
          received_bytes: 0,
          status: 'uploading',
          sha256: null,
          expires_at: '2026-12-16T15:00:00Z',
        },
      })
      .mockResolvedValueOnce({
        data: {
          upload_id: 'c'.repeat(32),
          filename: 'dataset.csv',
          mime_type: 'text/csv',
          size_bytes: 64,
          sha256: wholeSha,
          status: 'completed',
        },
      });
    apiPut.mockResolvedValue({ data: { ok: true } });

    const chunked = await uploadAttachmentsForChat([bigFile], { thresholdBytes: 16 });
    expect(chunked).toEqual({ mode: 'chunked', uploadIds: ['c'.repeat(32)] });

    // 3. When server says chunked_supported: false, falls back to multipart for files within 10 MB.
    resetUploadCapabilitiesCache();
    apiGet.mockResolvedValueOnce({
      data: {
        chunked_supported: false,
        transport: 'remote',
        chunk_bytes: 32,
        max_chunk_bytes: 4 * 1024 * 1024,
        threshold_bytes: 16,
        max_file_bytes: 10 * 1024 * 1024,
        max_total_bytes: 25 * 1024 * 1024,
        max_files: 20,
        fallback_max_file_bytes: 10 * 1024 * 1024,
        fallback_max_total_bytes: 25 * 1024 * 1024,
      },
    });
    const fallback = await uploadAttachmentsForChat([bigFile], { thresholdBytes: 16 });
    expect(fallback).toEqual({ mode: 'multipart' });
    expect((await getUploadCapabilities()).transport).toBe('remote');
  });

  it('allows large documents on localhost/Tailscale and enforces 10 MB cap on remote hosts', () => {
    const fakeLargePdf = new File(['x'], 'manual.pdf', { type: 'application/pdf' });
    Object.defineProperty(fakeLargePdf, 'size', { value: 40 * 1024 * 1024 });

    const localAccepted = checkFiles([fakeLargePdf], [], attachmentLimitsForHost(true));
    expect(localAccepted.error).toBeNull();
    expect(localAccepted.added).toHaveLength(1);

    const remoteRejected = checkFiles([fakeLargePdf], [], attachmentLimitsForHost(false));
    expect(remoteRejected.added).toHaveLength(0);
    expect(remoteRejected.error).toContain('10 MB');

    const fakeHugePdf = new File(['x'], 'too-huge.pdf', { type: 'application/pdf' });
    Object.defineProperty(fakeHugePdf, 'size', { value: 120 * 1024 * 1024 });
    const localTooBig = checkFiles([fakeHugePdf], [], attachmentLimitsForHost(true));
    expect(localTooBig.added).toHaveLength(0);
    expect(localTooBig.error).toContain('100 MB');

    // Images remain capped at 10 MB even on localhost.
    const fakeLargeImg = new File(['x'], 'photo.png', { type: 'image/png' });
    Object.defineProperty(fakeLargeImg, 'size', { value: 15 * 1024 * 1024 });
    const localImgRejected = checkFiles([fakeLargeImg], [], attachmentLimitsForHost(true));
    expect(localImgRejected.added).toHaveLength(0);
    expect(localImgRejected.error).toContain('10 MB');

    // Remote hosts still enforce the 25 MB combined total limit across multiple files.
    const remoteFiles = [1, 2, 3].map((i) => {
      const f = new File(['x'], `part-${i}.pdf`, { type: 'application/pdf' });
      Object.defineProperty(f, 'size', { value: 9 * 1024 * 1024 });
      return f;
    });
    const remoteTotalRejected = checkFiles(remoteFiles, [], attachmentLimitsForHost(false));
    expect(remoteTotalRejected.added).toHaveLength(2);
    expect(remoteTotalRejected.error).toMatch(/25 MB total/);
  });
});
