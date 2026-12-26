import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { FileCard, SyncAvailabilityBar } from '@/components/files/FileCards';
import type { ProducedFileDetails, ProducedFileRef } from '@/lib/producedFiles';

const mocks = vi.hoisted(() => ({
  loadDetails: vi.fn(),
  forgetDetails: vi.fn(),
  getFile: vi.fn(),
  downloadFile: vi.fn(),
  requestOpenFile: vi.fn(),
  pinProducedFileOffline: vi.fn(),
}));

vi.mock('@/lib/producedFiles', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/producedFiles')>()),
  loadDetails: mocks.loadDetails,
  forgetDetails: mocks.forgetDetails,
  getFile: mocks.getFile,
  downloadFile: mocks.downloadFile,
  requestOpenFile: mocks.requestOpenFile,
  pinProducedFileOffline: mocks.pinProducedFileOffline,
}));

const FILE: ProducedFileRef = {
  id: 'file-1',
  name: 'report.pdf',
  kind: 'pdf',
  mime_type: 'application/pdf',
  size: 2048,
  source: 'sandbox',
  shared: true,
  shown: true,
};

describe('FileCard download error normalization', () => {
  beforeEach(() => {
    mocks.loadDetails.mockReset().mockResolvedValue({
      ...FILE,
      created: '2026-12-22T00:00:00Z',
      session_id: 's1',
      task_id: '',
      agent: null,
      path: '/workspace/report.pdf',
      available: true,
    });
    mocks.downloadFile.mockReset();
    mocks.forgetDetails.mockReset();
    mocks.getFile.mockReset();
    mocks.requestOpenFile.mockReset();
    mocks.pinProducedFileOffline.mockReset();
  });

  it('normalizes FastAPI 422 array detail errors instead of crashing React', async () => {
    mocks.downloadFile.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 422,
        data: {
          detail: [
            { type: 'value_error', loc: ['path', 'id'], msg: 'Value error, Invalid file identifier' },
          ],
        },
      },
    });

    render(<FileCard file={FILE} />);
    fireEvent.click(screen.getByRole('button', { name: 'Download report.pdf' }));

    expect(await screen.findByText('Invalid file identifier')).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });

  it('normalizes object detail payloads and unknown shapes cleanly', async () => {
    mocks.downloadFile.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 409,
        data: { detail: { message: 'Sandbox is offline.' } },
      },
    });

    render(<FileCard file={FILE} />);
    fireEvent.click(screen.getByRole('button', { name: 'Download report.pdf' }));
    expect(await screen.findByText('Sandbox is offline.')).toBeInTheDocument();

    mocks.downloadFile.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 500,
        data: { detail: { code: 500 } },
      },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Download report.pdf' }));
    expect(await screen.findByText('Request failed (500).')).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });

  it('falls back to downloadFailed for non-Axios errors', async () => {
    mocks.downloadFile.mockRejectedValueOnce(new Error('missing url'));

    render(<FileCard file={FILE} />);
    fireEvent.click(screen.getByRole('button', { name: 'Download report.pdf' }));

    expect(await screen.findByText("The download didn't work. Try again.")).toBeInTheDocument();
  });
});

const makeVideo = (over: Partial<ProducedFileDetails> = {}): ProducedFileDetails => ({
  id: 'vid-1',
  name: 'demo.mp4',
  kind: 'video',
  mime_type: 'video/mp4',
  size: 10_485_760,
  source: 'server',
  shared: true,
  shown: true,
  created: '2026-12-22T00:00:00Z',
  session_id: 's1',
  task_id: '',
  agent: null,
  path: '/workspace/demo.mp4',
  available: true,
  ...over,
});

describe('FileCard offline availability & Pin offline', () => {
  beforeEach(() => {
    mocks.loadDetails.mockReset().mockImplementation((id: string) => Promise.resolve(makeVideo({ id })));
    mocks.getFile.mockReset();
    mocks.downloadFile.mockReset();
    mocks.requestOpenFile.mockReset().mockReturnValue(true);
    mocks.pinProducedFileOffline.mockReset();
  });

  it('omits availability strip when availability is absent', () => {
    render(<FileCard file={FILE} />);
    expect(screen.queryByRole('button', { name: 'Pin offline' })).toBeNull();
    expect(screen.queryByText('Available offline')).toBeNull();
  });

  it('renders available_offline and toggles Pin offline', async () => {
    const file = makeVideo({
      pinned_offline: false,
      availability: { state: 'available_offline', device_id: 'd0', device_name: 'This PC', pinned_offline: false, progress: 100, total: 100 },
    });
    mocks.loadDetails.mockResolvedValue(file);
    mocks.pinProducedFileOffline.mockResolvedValueOnce({
      ok: true,
      pinned_offline: true,
      availability: { ...file.availability!, pinned_offline: true },
    });

    render(<FileCard file={file} />);
    expect(screen.getByText('Available offline')).toBeInTheDocument();
    const pinBtn = screen.getByRole('button', { name: 'Pin offline' });
    expect(pinBtn).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(pinBtn);
    await waitFor(() => expect(mocks.pinProducedFileOffline).toHaveBeenCalledWith('vid-1', true));
    expect(await screen.findByRole('button', { name: 'Pinned offline' })).toHaveAttribute('aria-pressed', 'true');
    // Clicking Pin offline must not open the card
    expect(mocks.requestOpenFile).not.toHaveBeenCalled();
  });

  it('renders remote_online with device name and streams on click', () => {
    const file = makeVideo({
      available: false,
      availability: { state: 'remote_online', device_id: 'd1', device_name: 'Laptop', pinned_offline: false, progress: 0, total: 10_485_760 },
    });
    mocks.loadDetails.mockResolvedValue(file);

    render(<FileCard file={file} />);
    expect(screen.getByText('On Laptop')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Play demo.mp4' }));
    expect(mocks.requestOpenFile).toHaveBeenCalledWith('vid-1');
  });

  it('renders remote_offline with muted/disabled play and open controls plus pre-click hint', async () => {
    const file = makeVideo({
      available: false,
      availability: { state: 'remote_offline', device_id: 'd2', device_name: 'Studio PC', pinned_offline: false, progress: 0, total: 10_485_760 },
    });
    mocks.loadDetails.mockResolvedValue(file);
    mocks.pinProducedFileOffline.mockResolvedValueOnce({
      ok: true,
      pinned_offline: true,
      availability: { ...file.availability!, pinned_offline: true },
    });

    render(<FileCard file={file} />);
    expect(screen.getByText('Available when Studio PC is back online')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Play demo.mp4' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Download demo.mp4' })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Open demo.mp4' }));
    expect(mocks.requestOpenFile).not.toHaveBeenCalled();

    // Pin offline remains enabled so user can queue offline sync for when peer returns
    fireEvent.click(screen.getByRole('button', { name: 'Pin offline' }));
    await waitFor(() => expect(mocks.pinProducedFileOffline).toHaveBeenCalledWith('vid-1', true));
  });

  it('renders fetching progress and interrupted resume action', async () => {
    const fetching = makeVideo({
      id: 'vid-fetch',
      available: false,
      availability: { state: 'fetching', device_id: 'd1', device_name: 'Laptop', pinned_offline: false, progress: 400, total: 1000 },
    });
    mocks.loadDetails.mockResolvedValue(fetching);

    const { unmount } = render(<FileCard file={fetching} />);
    expect(screen.getByText('Fetching 40%')).toBeInTheDocument();
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '40');
    unmount();

    const interrupted = makeVideo({
      id: 'vid-int',
      available: false,
      availability: { state: 'interrupted', device_id: 'd1', device_name: 'Laptop', pinned_offline: false, progress: 400, total: 1000 },
    });
    mocks.loadDetails.mockResolvedValue(interrupted);
    mocks.getFile.mockResolvedValueOnce({
      ...interrupted,
      available: true,
      availability: { state: 'available_offline', device_id: 'd0', device_name: 'This PC', pinned_offline: false, progress: 1000, total: 1000 },
    });

    render(<FileCard file={interrupted} />);
    fireEvent.click(screen.getByRole('button', { name: 'Interrupted · Resume' }));
    await waitFor(() => expect(mocks.getFile).toHaveBeenCalledWith('vid-int', true));
    expect(await screen.findByText('Available offline')).toBeInTheDocument();
    expect(mocks.requestOpenFile).not.toHaveBeenCalled();
  });

  it('omits Pin offline button in SyncAvailabilityBar when onTogglePin is not provided', () => {
    render(
      <SyncAvailabilityBar
        availability={{
          state: 'available_offline',
          device_id: 'd0',
          device_name: 'This PC',
          pinned_offline: false,
          progress: 100,
          total: 100,
        }}
      />,
    );
    expect(screen.getByText('Available offline')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Pin offline|Pinned offline/ })).toBeNull();
  });

  it('refreshes remote_offline chat cards on retry and connectivity reconnect', async () => {
    const ref = {
      id: 'vid-reconn',
      name: 'demo.mp4',
      kind: 'video' as const,
      mime_type: 'video/mp4',
      size: 10_485_760,
      source: 'pc' as const,
      shared: true,
      shown: true,
    };
    const offline = makeVideo({
      id: 'vid-reconn',
      available: false,
      availability: { state: 'remote_offline', device_id: 'd2', device_name: 'Studio PC', pinned_offline: false, progress: 0, total: 10_485_760 },
    });
    const online = makeVideo({
      id: 'vid-reconn',
      available: false,
      availability: { state: 'remote_online', device_id: 'd2', device_name: 'Studio PC', pinned_offline: false, progress: 0, total: 10_485_760 },
    });

    // 1. Explicit Retry button clears stale cache and unlocks controls once peer is online.
    mocks.loadDetails.mockResolvedValueOnce(offline).mockResolvedValueOnce(online);
    const { unmount } = render(<FileCard file={ref} />);
    expect(await screen.findByText('Available when Studio PC is back online')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Play demo.mp4' })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(mocks.forgetDetails).toHaveBeenCalledWith('vid-reconn'));
    await waitFor(() => expect(mocks.loadDetails).toHaveBeenCalledWith('vid-reconn', true));
    expect(await screen.findByText('On Studio PC')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Play demo.mp4' })).not.toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Play demo.mp4' }));
    expect(mocks.requestOpenFile).toHaveBeenCalledWith('vid-reconn');
    unmount();

    // 2. Connectivity reconnect (online event) refreshes a mounted remote_offline card automatically.
    mocks.requestOpenFile.mockReset();
    mocks.loadDetails.mockResolvedValueOnce(offline).mockResolvedValueOnce(online);
    render(<FileCard file={ref} />);
    expect(await screen.findByText('Available when Studio PC is back online')).toBeInTheDocument();
    window.dispatchEvent(new Event('online'));
    expect(await screen.findByText('On Studio PC')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Download demo.mp4' })).not.toBeDisabled();
  });
});
