import { fireEvent, render, screen, waitFor } from '@testing-library/react';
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
});
