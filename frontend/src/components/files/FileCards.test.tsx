import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { FileCard } from '@/components/files/FileCards';
import type { ProducedFileRef } from '@/lib/producedFiles';

const mocks = vi.hoisted(() => ({
  loadDetails: vi.fn(),
  downloadFile: vi.fn(),
  requestOpenFile: vi.fn(),
}));

vi.mock('@/lib/producedFiles', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/producedFiles')>()),
  loadDetails: mocks.loadDetails,
  downloadFile: mocks.downloadFile,
  requestOpenFile: mocks.requestOpenFile,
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
    mocks.requestOpenFile.mockReset();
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
