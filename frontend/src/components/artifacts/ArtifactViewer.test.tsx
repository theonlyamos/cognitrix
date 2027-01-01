import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ArtifactViewer } from './ArtifactViewer';
import type { PageDetail } from '@/lib/artifactPages';

const { get, post, put, patch, del } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  del: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, put, patch, delete: del },
}));

vi.mock('@/components/artifacts/ArtifactFrame', () => ({
  ArtifactFrame: ({ title }: { title: string }) => <div data-testid="artifact-frame">{title}</div>,
}));

const makePage = (over: Partial<PageDetail> = {}): PageDetail => ({
  id: 'p1',
  title: 'Quarterly Plan',
  format: 'markdown',
  version: 4,
  head_version_id: 'v4-laptop',
  viewer_version: 4,
  size_bytes: 2048,
  role: 'owner',
  owner: { id: 'u1', name: 'Ada' },
  agent: { id: 'a1', name: 'Analyst' },
  session_id: 's1',
  task_id: '',
  live: false,
  access: 'private',
  pinned: false,
  powers: [],
  open_comments: 0,
  created: '2026-12-20 10:00:00',
  updated: '2026-12-26 12:00:00',
  frame_url: '/api/v1/artifact-frame/tok-4',
  versions: [
    {
      id: 'v4-laptop',
      number: 4,
      note: 'Updated revenue targets',
      created: '2026-12-26 12:00:00',
      size_bytes: 2048,
      by_task: false,
      parent_version_id: 'v3-laptop',
      made_on: 'dev-laptop',
      made_on_name: 'Laptop',
    },
    {
      id: 'v4-desktop',
      number: 4,
      note: 'Adjusted hiring headcount',
      created: '2026-12-26 11:58:00',
      size_bytes: 1980,
      by_task: false,
      parent_version_id: 'v3-laptop',
      made_on: 'dev-desktop',
      made_on_name: 'Studio PC',
    },
    {
      id: 'v3-laptop',
      number: 3,
      note: 'Initial Q4 draft',
      created: '2026-12-25 09:00:00',
      size_bytes: 1500,
      by_task: false,
      parent_version_id: '',
      made_on: 'dev-laptop',
      made_on_name: 'Laptop',
    },
  ],
  task: null,
  origin: null,
  allowed_powers: [],
  consent_asked: true,
  share_version: 0,
  public_url: '',
  ...over,
});

describe('ArtifactViewer concurrent version history & Pin offline', () => {
  beforeEach(() => {
    [get, post, put, patch, del].forEach((fn) => fn.mockReset());
  });

  it('shows device provenance, highlights sibling concurrent versions keyed by version.id, and requests source by version_id', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const detail = makePage();
    get.mockImplementation(async (url: string, opts?: { params?: Record<string, unknown> }) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') return { data: { url: '/api/v1/artifact-frame/tok-v', version: opts?.params?.v ?? 4 } };
      if (url === '/artifact-pages/p1/source') {
        const vid = opts?.params?.version_id;
        return { data: { version: 4, source: vid === 'v4-desktop' ? '# Studio PC edit' : '# Laptop edit' } };
      }
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const versionButton = await screen.findByRole('button', { name: 'Version' });
    expect(versionButton).toHaveTextContent('v4 · Laptop');
    // Pin offline button is omitted when availability is absent
    expect(screen.queryByRole('button', { name: 'Pin offline' })).toBeNull();

    fireEvent.click(versionButton);
    const items = screen.getAllByRole('menuitemradio');
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveAttribute('data-version-id', 'v4-laptop');
    expect(items[0]).toHaveAttribute('data-concurrent', 'true');
    expect(items[0]).toHaveTextContent('v4 · Laptop');
    expect(items[0]).toHaveTextContent('Concurrent edit');

    expect(items[1]).toHaveAttribute('data-version-id', 'v4-desktop');
    expect(items[1]).toHaveAttribute('data-concurrent', 'true');
    expect(items[1]).toHaveTextContent('v4 · Studio PC');
    expect(items[1]).toHaveTextContent('Concurrent edit');

    expect(items[2]).toHaveAttribute('data-version-id', 'v3-laptop');
    expect(items[2]).not.toHaveAttribute('data-concurrent');

    // No React duplicate-key warning when two versions share number 4
    const keyWarnings = errorSpy.mock.calls.filter((args) => String(args[0]).includes('same key'));
    expect(keyWarnings).toHaveLength(0);
    errorSpy.mockRestore();

    // Selecting the concurrent sibling v4 · Studio PC requests its distinct version_id frame & source
    get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') {
        return { data: { url: `/api/v1/artifact-frame/tok-${config?.params?.version_id ?? 'head'}`, version: 4, version_id: config?.params?.version_id ?? '' } };
      }
      if (url === '/artifact-pages/p1/source') {
        return {
          data: {
            version: 4,
            source: config?.params?.version_id === 'v4-desktop' ? '# Studio PC edit' : '# Laptop edit',
          },
        };
      }
      return { data: {} };
    });
    fireEvent.click(items[1]);
    expect(versionButton).toHaveTextContent('v4 · Studio PC');
    await waitFor(() => expect(get).toHaveBeenCalledWith('/artifact-pages/p1/frame', {
      params: { v: 4, version_id: 'v4-desktop' },
    }));
    fireEvent.click(screen.getByRole('tab', { name: 'code' }));
    await waitFor(() => expect(get).toHaveBeenCalledWith('/artifact-pages/p1/source', {
      params: { v: 4, version_id: 'v4-desktop' },
    }));
    expect(await screen.findByText('# Studio PC edit')).toBeInTheDocument();
  });

  it('shows and toggles Pin offline in the viewer toolbar when availability is present', async () => {
    const detail = makePage({
      pinned_offline: false,
      availability: {
        state: 'available_offline',
        device_id: 'dev-laptop',
        device_name: 'Laptop',
        pinned_offline: false,
        progress: 2048,
        total: 2048,
      },
    });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      return { data: {} };
    });
    put.mockResolvedValueOnce({
      data: {
        ok: true,
        pinned_offline: true,
        availability: { ...detail.availability!, pinned_offline: true },
      },
    });
    put.mockResolvedValueOnce({
      data: {
        ok: true,
        pinned_offline: false,
        availability: { ...detail.availability!, pinned_offline: false },
      },
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const pinBtn = await screen.findByRole('button', { name: 'Pin offline' });
    expect(pinBtn).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(pinBtn);
    await waitFor(() => expect(put).toHaveBeenCalledWith('/artifact-pages/p1/pin-offline', { pinned: true }));
    const unpinBtn = await screen.findByRole('button', { name: 'Unpin offline' });
    expect(unpinBtn).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(unpinBtn);
    await waitFor(() => expect(put).toHaveBeenLastCalledWith('/artifact-pages/p1/pin-offline', { pinned: false }));
    expect(await screen.findByRole('button', { name: 'Pin offline' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('hides Pin offline toolbar button for non-owners even when availability is present', async () => {
    const detail = makePage({
      role: 'view',
      pinned_offline: false,
      availability: {
        state: 'available_offline',
        device_id: 'dev-laptop',
        device_name: 'Laptop',
        pinned_offline: false,
        progress: 2048,
        total: 2048,
      },
    });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: false } };
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    await screen.findByRole('button', { name: 'Version' });
    expect(screen.queryByRole('button', { name: 'Pin offline' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Unpin offline' })).toBeNull();
  });

  it('sends active version_id when submitting a comment on a concurrent version', async () => {
    const detail = makePage();
    get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') {
        return { data: { url: '/api/v1/artifact-frame/tok-desktop', version: 4, version_id: config?.params?.version_id ?? '' } };
      }
      return { data: {} };
    });
    post.mockResolvedValueOnce({ data: { threads: [], agent: '', id: 't1' } });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const versionButton = await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(versionButton);
    fireEvent.click(screen.getAllByRole('menuitemradio')[1]);
    await waitFor(() => expect(versionButton).toHaveTextContent('v4 · Studio PC'));

    fireEvent.click(screen.getByTitle('Comments'));
    const commentsRegion = screen.getByRole('region', { name: 'Comments' });
    fireEvent.change(within(commentsRegion).getByRole('textbox', { name: 'Comment' }), {
      target: { value: 'Check Studio PC numbers' },
    });
    fireEvent.click(within(commentsRegion).getByRole('button', { name: 'Comment' }));

    await waitFor(() => expect(post).toHaveBeenCalledWith('/artifact-pages/p1/comments', {
      body: 'Check Studio PC numbers',
      thread_id: '',
      anchor: null,
      version: 4,
      version_id: 'v4-desktop',
      send_to_agent: false,
    }));
  });

  it('shows concurrent-edit banner without made_on_name and restores concurrent version by version_id', async () => {
    const detail = makePage({
      versions: [
        {
          id: 'v4-laptop',
          number: 4,
          note: 'Head edit',
          created: '2026-12-26 12:00:00',
          size_bytes: 2048,
          by_task: false,
          parent_version_id: 'v3-laptop',
          made_on: 'dev-laptop',
          made_on_name: 'Laptop',
        },
        {
          id: 'v4-anon',
          number: 4,
          note: 'Anonymous peer edit',
          created: '2026-12-26 11:58:00',
          size_bytes: 1980,
          by_task: false,
          parent_version_id: 'v3-laptop',
          made_on: '',
          made_on_name: '',
        },
      ],
    });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') return { data: { url: '/api/v1/artifact-frame/tok-anon', version: 4, version_id: 'v4-anon' } };
      return { data: {} };
    });
    post.mockResolvedValueOnce({ data: { ok: true } });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const versionButton = await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(versionButton);
    fireEvent.click(screen.getAllByRole('menuitemradio')[1]);

    expect(await screen.findByText('Concurrent edit · v4.')).toBeInTheDocument();
    expect(screen.queryByText("You're looking at version 4. The latest is 4.")).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Restore version 4' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/artifact-pages/p1/restore', {
      version: 4,
      version_id: 'v4-anon',
    }));
    await waitFor(() => expect(screen.queryByText('Concurrent edit · v4.')).toBeNull());
  });

  it('does not refetch /frame in a loop when /frame responds with an empty version_id', async () => {
    const detail = makePage();
    let frameCalls = 0;
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') {
        frameCalls += 1;
        return { data: { url: '/api/v1/artifact-frame/tok-desktop', version: 4, version_id: '' } };
      }
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const versionButton = await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(versionButton);
    fireEvent.click(screen.getAllByRole('menuitemradio')[1]);

    await waitFor(() => expect(frameCalls).toBe(1));
    await new Promise((r) => setTimeout(r, 30));
    expect(frameCalls).toBe(1);
  });

  it('moves keyboard focus to the checked menuitemradio when opening the versions menu', async () => {
    const detail = makePage();
    get.mockImplementation(async (url: string, config?: { params?: Record<string, unknown> }) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/frame') {
        return { data: { url: '/api/v1/artifact-frame/tok-v', version: 4, version_id: config?.params?.version_id ?? '' } };
      }
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    const versionButton = await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(versionButton);
    const firstOpenItems = screen.getAllByRole('menuitemradio');
    expect(firstOpenItems[0]).toHaveAttribute('aria-checked', 'true');
    expect(firstOpenItems[0]).toHaveFocus();

    // Select the second item, wait for its frame fetch, then reopen: focus should land on the newly checked item
    fireEvent.click(firstOpenItems[1]);
    await waitFor(() => expect(get).toHaveBeenCalledWith('/artifact-pages/p1/frame', {
      params: { v: 4, version_id: 'v4-desktop' },
    }));
    fireEvent.click(versionButton);
    const secondOpenItems = screen.getAllByRole('menuitemradio');
    expect(secondOpenItems[1]).toHaveAttribute('aria-checked', 'true');
    expect(secondOpenItems[1]).toHaveFocus();
  });
});

describe('ArtifactViewer PDF download', () => {
  beforeEach(() => {
    [get, post, put, patch, del].forEach((fn) => fn.mockReset());
  });

  it.each([
    { format: 'markdown' as const, expectedPrev: 'Download Markdown', expectPdf: true },
    { format: 'html' as const, expectedPrev: 'Download HTML', expectPdf: true },
    { format: 'sheet' as const, expectedPrev: 'Download JSON', expectPdf: false },
    { format: 'whiteboard' as const, expectedPrev: 'Download JSON', expectPdf: false },
  ])('renders Download PDF only for markdown/html immediately after Download $format', async ({ format, expectedPrev, expectPdf }) => {
    const detail = makePage({ format });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/source') return { data: { source: '{}', version: 4, version_id: 'v4-laptop' } };
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    const labels = screen.getAllByRole('menuitem').map((el) => el.textContent?.trim());
    const prevIdx = labels.indexOf(expectedPrev);
    expect(prevIdx).toBeGreaterThanOrEqual(0);

    if (expectPdf) {
      expect(labels[prevIdx + 1]).toBe('Download PDF');
    } else {
      expect(labels).not.toContain('Download PDF');
    }
  });

  it('downloads PDF for the active concurrent version, shows Preparing PDF notice, and clears it on success', async () => {
    const detail = makePage({ title: 'Q4: Plan / Draft*?' });
    let resolvePdf!: (value: { data: Blob }) => void;
    const pdfPromise = new Promise<{ data: Blob }>((resolve) => { resolvePdf = resolve; });

    get.mockImplementation((url: string, config?: { params?: Record<string, unknown> }) => {
      if (url === '/artifact-pages/p1') return Promise.resolve({ data: detail });
      if (url === '/artifact-pages/p1/comments') return Promise.resolve({ data: { threads: [], can_send: true } });
      if (url === '/artifact-pages/p1/frame') {
        return Promise.resolve({
          data: { url: '/api/v1/artifact-frame/tok-desktop', version: 4, version_id: config?.params?.version_id ?? '' },
        });
      }
      if (url === '/artifact-pages/p1/pdf') return pdfPromise;
      return Promise.resolve({ data: {} });
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn(() => 'blob:pdf-123');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true, writable: true });

    const clicks: Array<{ href: string; download: string }> = [];
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      clicks.push({ href: this.href, download: this.download });
    });

    try {
      render(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );

      const versionButton = await screen.findByRole('button', { name: 'Version' });
      fireEvent.click(versionButton);
      fireEvent.click(screen.getAllByRole('menuitemradio')[1]);
      await waitFor(() => expect(versionButton).toHaveTextContent('v4 · Studio PC'));

      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

      await waitFor(() => expect(get).toHaveBeenCalledWith('/artifact-pages/p1/pdf', {
        params: { v: 4, version_id: 'v4-desktop' },
        responseType: 'blob',
        signal: expect.any(AbortSignal),
      }));
      expect(screen.getByRole('status')).toHaveTextContent('Preparing PDF…');

      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      const busyItem = screen.getByRole('menuitem', { name: 'Preparing PDF…' });
      expect(busyItem).toBeDisabled();
      expect(busyItem).toHaveAttribute('aria-busy', 'true');
      fireEvent.click(screen.getByRole('button', { name: 'More' }));

      const pdfBlob = new Blob(['%PDF-1.4'], { type: 'application/pdf' });
      resolvePdf({ data: pdfBlob });

      await waitFor(() => expect(createObjectURL).toHaveBeenCalledWith(pdfBlob));
      expect(clicks).toEqual([{ href: 'blob:pdf-123', download: 'Q4_ Plan _ Draft__.pdf' }]);
      await waitFor(() => expect(screen.queryByText('Preparing PDF…')).toBeNull());

      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      const readyItem = screen.getByRole('menuitem', { name: 'Download PDF' });
      expect(readyItem).not.toBeDisabled();
      expect(readyItem).not.toHaveAttribute('aria-busy');
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreateObjectURL, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevokeObjectURL, configurable: true, writable: true });
    }
  });

  it('surfaces backend detail from a JSON Blob error response in the status notice', async () => {
    const detail = makePage({ format: 'html' });
    const errBlob = new Blob([JSON.stringify({ detail: 'PDF renderer unavailable' })], { type: 'application/json' });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/pdf') {
        throw { isAxiosError: true, response: { status: 503, data: errBlob } };
      }
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('PDF renderer unavailable'));
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    expect(screen.getByRole('menuitem', { name: 'Download PDF' })).not.toBeDisabled();
  });

  it('falls back to a generic notice when PDF error response is a non-JSON Blob', async () => {
    const detail = makePage({ format: 'html' });
    const errBlob = new Blob(['<html>502 Bad Gateway</html>'], { type: 'text/html' });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/pdf') {
        throw { isAxiosError: true, response: { status: 502, data: errBlob } };
      }
      return { data: {} };
    });

    render(
      <MemoryRouter>
        <ArtifactViewer pageId="p1" variant="page" />
      </MemoryRouter>,
    );

    await screen.findByRole('button', { name: 'Version' });
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Could not download it.'));
  });

  it('aborts in-flight PDF download on pageId switch, clears Preparing PDF notice, and ignores stale responses across A -> B -> A', async () => {
    const pageA = makePage({ id: 'p1', title: 'Page A' });
    const pageB = makePage({ id: 'p2', title: 'Page B' });
    let resolvePdfA!: (value: { data: Blob }) => void;
    const pdfPromiseA = new Promise<{ data: Blob }>((resolve) => { resolvePdfA = resolve; });
    let capturedSignal: AbortSignal | undefined;

    get.mockImplementation((url: string, config?: { signal?: AbortSignal }) => {
      if (url === '/artifact-pages/p1') return Promise.resolve({ data: pageA });
      if (url === '/artifact-pages/p2') return Promise.resolve({ data: pageB });
      if (url === '/artifact-pages/p1/comments' || url === '/artifact-pages/p2/comments') {
        return Promise.resolve({ data: { threads: [], can_send: true } });
      }
      if (url === '/artifact-pages/p1/pdf') {
        capturedSignal = config?.signal;
        return pdfPromiseA;
      }
      return Promise.resolve({ data: {} });
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn(() => 'blob:stale-pdf');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true, writable: true });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      const { rerender } = render(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );

      await screen.findByRole('heading', { name: 'Page A' });
      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

      await waitFor(() => expect(capturedSignal).toBeDefined());
      expect(capturedSignal!.aborted).toBe(false);
      expect(screen.getByRole('status')).toHaveTextContent('Preparing PDF…');

      // Switch to Page B: in-flight request is aborted and Preparing PDF notice is cleared
      rerender(
        <MemoryRouter>
          <ArtifactViewer pageId="p2" variant="page" />
        </MemoryRouter>,
      );
      await screen.findByRole('heading', { name: 'Page B' });
      expect(capturedSignal!.aborted).toBe(true);
      expect(screen.queryByText('Preparing PDF…')).toBeNull();

      // Switch back to Page A, then resolve the stale earlier promise: must not download or mutate notice
      rerender(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );
      await screen.findByRole('heading', { name: 'Page A' });

      resolvePdfA({ data: new Blob(['%PDF-1.4'], { type: 'application/pdf' }) });
      await new Promise((r) => setTimeout(r, 20));

      expect(createObjectURL).not.toHaveBeenCalled();
      expect(clickSpy).not.toHaveBeenCalled();
      expect(screen.queryByRole('status')).toBeNull();
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreateObjectURL, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevokeObjectURL, configurable: true, writable: true });
    }
  });

  it('aborts in-flight PDF download on unmount and never triggers a download', async () => {
    const detail = makePage({ title: 'Unmount Report' });
    let resolvePdf!: (value: { data: Blob }) => void;
    const pdfPromise = new Promise<{ data: Blob }>((resolve) => { resolvePdf = resolve; });
    let capturedSignal: AbortSignal | undefined;

    get.mockImplementation((url: string, config?: { signal?: AbortSignal }) => {
      if (url === '/artifact-pages/p1') return Promise.resolve({ data: detail });
      if (url === '/artifact-pages/p1/comments') return Promise.resolve({ data: { threads: [], can_send: true } });
      if (url === '/artifact-pages/p1/pdf') {
        capturedSignal = config?.signal;
        return pdfPromise;
      }
      return Promise.resolve({ data: {} });
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createObjectURL = vi.fn(() => 'blob:unmounted-pdf');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true, writable: true });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      const { unmount } = render(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );

      await screen.findByRole('button', { name: 'Version' });
      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

      await waitFor(() => expect(capturedSignal).toBeDefined());
      expect(capturedSignal!.aborted).toBe(false);

      unmount();
      expect(capturedSignal!.aborted).toBe(true);

      resolvePdf({ data: new Blob(['%PDF-1.4'], { type: 'application/pdf' }) });
      await new Promise((r) => setTimeout(r, 20));

      expect(createObjectURL).not.toHaveBeenCalled();
      expect(clickSpy).not.toHaveBeenCalled();
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreateObjectURL, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevokeObjectURL, configurable: true, writable: true });
    }
  });

  it.each([
    { title: 'Invoice.pdf', expected: 'Invoice.pdf' },
    { title: '...', expected: 'artifact.pdf' },
    { title: '.pdf', expected: 'artifact.pdf' },
  ])('sanitizes PDF download filename for "$title" to "$expected"', async ({ title, expected }) => {
    const detail = makePage({ title });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: true } };
      if (url === '/artifact-pages/p1/pdf') return { data: new Blob(['%PDF-1.4'], { type: 'application/pdf' }) };
      return { data: {} };
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, 'createObjectURL', { value: vi.fn(() => 'blob:sanitized'), configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: vi.fn(), configurable: true, writable: true });
    const downloads: string[] = [];
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download);
    });

    try {
      render(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );

      await screen.findByRole('button', { name: 'Version' });
      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Download PDF' }));

      await waitFor(() => expect(downloads).toEqual([expected]));
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreateObjectURL, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevokeObjectURL, configurable: true, writable: true });
    }
  });

  it('allows read-only viewers (role: view) to see and trigger Download PDF', async () => {
    const detail = makePage({ role: 'view', title: 'Shared Memo' });
    get.mockImplementation(async (url: string) => {
      if (url === '/artifact-pages/p1') return { data: detail };
      if (url === '/artifact-pages/p1/comments') return { data: { threads: [], can_send: false } };
      if (url === '/artifact-pages/p1/pdf') return { data: new Blob(['%PDF-1.4'], { type: 'application/pdf' }) };
      return { data: {} };
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, 'createObjectURL', { value: vi.fn(() => 'blob:viewer-pdf'), configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: vi.fn(), configurable: true, writable: true });
    const downloads: string[] = [];
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download);
    });

    try {
      render(
        <MemoryRouter>
          <ArtifactViewer pageId="p1" variant="page" />
        </MemoryRouter>,
      );

      await screen.findByRole('button', { name: 'Version' });
      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      const pdfBtn = screen.getByRole('menuitem', { name: 'Download PDF' });
      expect(pdfBtn).toBeEnabled();
      fireEvent.click(pdfBtn);

      await waitFor(() => expect(get).toHaveBeenCalledWith('/artifact-pages/p1/pdf', {
        params: { v: 4, version_id: 'v4-laptop' },
        responseType: 'blob',
        signal: expect.any(AbortSignal),
      }));
      await waitFor(() => expect(downloads).toEqual(['Shared Memo.pdf']));
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreateObjectURL, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevokeObjectURL, configurable: true, writable: true });
    }
  });
});
