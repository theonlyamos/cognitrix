import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import { fetchExternalImageBlobUrl } from '@/lib/externalImage';

const origCreateObjectURL = URL.createObjectURL;
const origRevokeObjectURL = URL.revokeObjectURL;
let createObjectUrlMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  createObjectUrlMock = vi.fn().mockReturnValue('blob:https://app.local/img-default');
  Object.defineProperty(URL, 'createObjectURL', {
    value: createObjectUrlMock,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    value: vi.fn(),
    configurable: true,
    writable: true,
  });
});

afterEach(() => {
  Object.defineProperty(URL, 'createObjectURL', {
    value: origCreateObjectURL,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    value: origRevokeObjectURL,
    configurable: true,
    writable: true,
  });
  vi.restoreAllMocks();
});

describe('fetchExternalImageBlobUrl', () => {
  it.each([
    'image/png',
    'image/jpeg',
    'image/gif',
    'image/webp',
    'image/avif',
  ])('POSTs to /media/external-image and returns a blob: URL for %s', async (mime) => {
    const blob = new Blob([new Uint8Array([1, 2, 3])], { type: mime });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: blob,
      headers: { 'content-type': mime },
    } as never);
    createObjectUrlMock.mockReturnValueOnce('blob:https://app.local/img-1');

    const controller = new AbortController();
    const url = await fetchExternalImageBlobUrl('https://cdn.example.com/photo.img', controller.signal);

    expect(url).toBe('blob:https://app.local/img-1');
    expect(postSpy).toHaveBeenCalledWith(
      '/media/external-image',
      { url: 'https://cdn.example.com/photo.img' },
      { responseType: 'blob', signal: controller.signal },
    );
    expect(createObjectUrlMock).toHaveBeenCalledWith(blob);
  });

  it('falls back to response content-type header when blob.type is empty', async () => {
    const blob = new Blob([new Uint8Array([1, 2, 3])]);
    vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: blob,
      headers: { 'content-type': 'image/webp; charset=binary' },
    } as never);
    createObjectUrlMock.mockReturnValueOnce('blob:https://app.local/webp-1');

    const url = await fetchExternalImageBlobUrl('https://cdn.example.com/a.webp');
    expect(url).toBe('blob:https://app.local/webp-1');
    expect(createObjectUrlMock).toHaveBeenCalledTimes(1);
    const passedBlob = createObjectUrlMock.mock.calls[0][0] as Blob;
    expect(passedBlob.type).toBe('image/webp');
  });

  it('falls back to response content-type header when blob.type is application/octet-stream', async () => {
    const blob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], {
      type: 'application/octet-stream',
    });
    vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: blob,
      headers: { 'content-type': 'image/png; charset=binary' },
    } as never);
    createObjectUrlMock.mockReturnValueOnce('blob:https://app.local/png-fallback');

    const url = await fetchExternalImageBlobUrl('https://cdn.example.com/a.png');
    expect(url).toBe('blob:https://app.local/png-fallback');
    expect(createObjectUrlMock).toHaveBeenCalledTimes(1);
    const passedBlob = createObjectUrlMock.mock.calls[0][0] as Blob;
    expect(passedBlob.type).toBe('image/png');
  });

  it('rejects image/svg+xml blob even if content-type header claims image/png', async () => {
    const blob = new Blob(['<svg/>'], { type: 'image/svg+xml' });
    vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: blob,
      headers: { 'content-type': 'image/png' },
    } as never);

    await expect(fetchExternalImageBlobUrl('https://cdn.example.com/bad.svg')).rejects.toThrow(
      /Unsupported external image MIME type/i,
    );
    expect(createObjectUrlMock).not.toHaveBeenCalled();
  });

  it.each(['image/svg+xml', 'text/html', 'application/octet-stream', ''])(
    'rejects disallowed MIME type %j without creating an object URL',
    async (badMime) => {
      const blob = new Blob(['<svg/>'], { type: badMime });
      vi.spyOn(api, 'post').mockResolvedValueOnce({
        data: blob,
        headers: { 'content-type': badMime },
      } as never);

      await expect(fetchExternalImageBlobUrl('https://cdn.example.com/bad.svg')).rejects.toThrow(
        /Unsupported external image MIME type/i,
      );
      expect(createObjectUrlMock).not.toHaveBeenCalled();
    },
  );

  it('aborts without creating an object URL if signal was aborted before completion', async () => {
    const controller = new AbortController();
    const blob = new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' });
    vi.spyOn(api, 'post').mockImplementationOnce(async () => {
      controller.abort();
      return { data: blob, headers: { 'content-type': 'image/png' } } as never;
    });

    await expect(
      fetchExternalImageBlobUrl('https://cdn.example.com/a.png', controller.signal),
    ).rejects.toThrow(/Aborted/i);
    expect(createObjectUrlMock).not.toHaveBeenCalled();
  });
});
