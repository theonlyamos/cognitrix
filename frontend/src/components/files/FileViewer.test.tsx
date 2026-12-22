import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { FileViewer } from '@/components/files/FileViewer';
import { SelectionReply } from '@/components/SelectionReply';
import { MAX_QUOTE_CHARS } from '@/lib/quoteReply';
import type { FilePreview, ProducedFileDetails } from '@/lib/producedFiles';

const mocks = vi.hoisted(() => ({
  loadDetails: vi.fn(),
  getPreview: vi.fn(),
  getFile: vi.fn(),
  downloadFile: vi.fn(),
  forgetDetails: vi.fn(),
}));

vi.mock('@/lib/producedFiles', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/producedFiles')>(),
  loadDetails: mocks.loadDetails,
  getPreview: mocks.getPreview,
  getFile: mocks.getFile,
  downloadFile: mocks.downloadFile,
  forgetDetails: mocks.forgetDetails,
}));

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => <div data-testid="md-preview"><p>{content}</p></div>,
}));

const flush = () => act(async () => { await new Promise((r) => requestAnimationFrame(() => r(null))); });

function makeFile(overrides: Partial<ProducedFileDetails> = {}): ProducedFileDetails {
  return {
    id: 'file-1',
    name: 'server.py',
    kind: 'code',
    mime_type: 'text/x-python',
    size: 512,
    source: 'sandbox',
    shared: true,
    shown: true,
    created: '2026-12-16T08:00:00Z',
    session_id: 's1',
    task_id: '',
    agent: { id: 'a1', name: 'Coder' },
    path: '/workspace/server.py',
    available: true,
    ...overrides,
  };
}

function selectRange(startNode: Node, startOffset: number, endNode: Node, endOffset: number) {
  const range = document.createRange();
  range.setStart(startNode, startOffset);
  range.setEnd(endNode, endOffset);
  const sel = window.getSelection()!;
  sel.removeAllRanges();
  sel.addRange(range);
}

describe('FileViewer selection quoting', () => {
  beforeEach(() => {
    mocks.loadDetails.mockReset();
    mocks.getPreview.mockReset();
    mocks.getFile.mockReset();
    mocks.downloadFile.mockReset();
    mocks.forgetDetails.mockReset();
    window.getSelection()?.removeAllRanges();
  });

  it('quotes multi-line code selections with filename and line range, clears selection, and omits line numbers', async () => {
    const onQuote = vi.fn();
    mocks.loadDetails.mockResolvedValue(makeFile());
    mocks.getPreview.mockResolvedValue({
      kind: 'text',
      text: 'import os\ndef start():\n    port = 8080\n    return port\nprint(start())',
    } satisfies FilePreview);

    render(<FileViewer fileId="file-1" onClose={vi.fn()} onQuote={onQuote} />);
    await waitFor(() => expect(document.querySelector('[data-file-line="4"]')).not.toBeNull());

    const line2 = document.querySelector('[data-file-line="2"] [data-file-line-text]')!.firstChild!;
    const line4 = document.querySelector('[data-file-line="4"] [data-file-line-text]')!.firstChild!;
    selectRange(line2, 0, line4, line4.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();

    const quoteButton = screen.getByRole('button', { name: 'Quote' });
    fireEvent.click(quoteButton);

    expect(onQuote).toHaveBeenCalledWith('server.py:L2-L4\ndef start():\n    port = 8080\n    return port');
    expect(window.getSelection()?.rangeCount).toBe(0);
    expect(screen.queryByRole('button', { name: 'Quote' })).toBeNull();
  });

  it('quotes a single code line with L<n> and caps oversized selections via MAX_QUOTE_CHARS', async () => {
    const onQuote = vi.fn();
    const longLine = 'a'.repeat(MAX_QUOTE_CHARS + 150);
    mocks.loadDetails.mockResolvedValue(makeFile({ name: 'long.txt', kind: 'text', mime_type: 'text/plain' }));
    mocks.getPreview.mockResolvedValue({
      kind: 'text',
      text: `header\n${longLine}`,
    } satisfies FilePreview);

    render(<FileViewer fileId="file-1" onClose={vi.fn()} onQuote={onQuote} />);
    await waitFor(() => expect(document.querySelector('[data-file-line="2"]')).not.toBeNull());

    const line2 = document.querySelector('[data-file-line="2"] [data-file-line-text]')!.firstChild!;
    selectRange(line2, 0, line2, line2.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();

    fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
    expect(onQuote).toHaveBeenCalledTimes(1);
    const quoted = onQuote.mock.calls[0][0] as string;
    expect(quoted.startsWith('long.txt:L2\n')).toBe(true);
    expect(quoted).toHaveLength(MAX_QUOTE_CHARS + 1);
    expect(quoted.endsWith('…')).toBe(true);
  });

  it('quotes selected text from markdown previews with filename context', async () => {
    const onQuote = vi.fn();
    mocks.loadDetails.mockResolvedValue(makeFile({ name: 'README.md', kind: 'text', mime_type: 'text/markdown' }));
    mocks.getPreview.mockResolvedValue({
      kind: 'text',
      text: 'Run pytest before pushing.',
    } satisfies FilePreview);

    render(<FileViewer fileId="file-1" onClose={vi.fn()} onQuote={onQuote} />);
    const md = await screen.findByTestId('md-preview');
    const textNode = md.querySelector('p')!.firstChild!;
    selectRange(textNode, 0, textNode, textNode.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();

    fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
    expect(onQuote).toHaveBeenCalledWith('README.md\nRun pytest before pushing.');
  });

  it('keeps assistant SelectionReply and FileViewer quoting independent', async () => {
    const onReply = vi.fn();
    const onQuote = vi.fn();
    mocks.loadDetails.mockResolvedValue(makeFile());
    mocks.getPreview.mockResolvedValue({ kind: 'text', text: 'first line\nsecond line' } satisfies FilePreview);

    render(
      <div>
        <div data-reply-source=""><p data-testid="assistant-msg">Assistant explanation</p></div>
        <SelectionReply onReply={onReply} />
        <FileViewer fileId="file-1" onClose={vi.fn()} onQuote={onQuote} />
      </div>,
    );
    await waitFor(() => expect(document.querySelector('[data-file-line="1"]')).not.toBeNull());

    // Selecting assistant text triggers Reply only.
    const assistantText = screen.getByTestId('assistant-msg').firstChild!;
    selectRange(assistantText, 0, assistantText, assistantText.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();
    expect(screen.getByRole('button', { name: 'Reply' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Quote' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Reply' }));
    expect(onReply).toHaveBeenCalledWith('Assistant explanation');
    expect(onQuote).not.toHaveBeenCalled();

    // Selecting file text triggers Quote only.
    const line1 = document.querySelector('[data-file-line="1"] [data-file-line-text]')!.firstChild!;
    selectRange(line1, 0, line1, line1.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();
    expect(screen.getByRole('button', { name: 'Quote' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reply' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Quote' }));
    expect(onQuote).toHaveBeenCalledWith('server.py:L1\nfirst line');
    expect(onReply).toHaveBeenCalledTimes(1);
  });

  it('does not show Quote when onQuote is omitted', async () => {
    mocks.loadDetails.mockResolvedValue(makeFile());
    mocks.getPreview.mockResolvedValue({ kind: 'text', text: 'line one' } satisfies FilePreview);

    render(<FileViewer fileId="file-1" onClose={vi.fn()} />);
    await waitFor(() => expect(document.querySelector('[data-file-line="1"]')).not.toBeNull());

    const line1 = document.querySelector('[data-file-line="1"] [data-file-line-text]')!.firstChild!;
    selectRange(line1, 0, line1, line1.textContent!.length);
    fireEvent.pointerUp(document);
    await flush();

    expect(screen.queryByRole('button', { name: 'Quote' })).toBeNull();
  });
});

describe('FileViewer error normalization', () => {
  beforeEach(() => {
    mocks.loadDetails.mockReset();
    mocks.getPreview.mockReset();
    mocks.getFile.mockReset();
    mocks.downloadFile.mockReset();
    mocks.forgetDetails.mockReset();
  });

  it('normalizes array detail errors when loading a file fails', async () => {
    mocks.loadDetails.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 422,
        data: {
          detail: [{ type: 'value_error', loc: ['path', 'id'], msg: 'Value error, Bad file id' }],
        },
      },
    });

    render(<FileViewer fileId="file-1" onClose={vi.fn()} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Bad file id');
    expect(alert.textContent).not.toContain('[object Object]');
  });

  it('normalizes object detail errors when previewing fails', async () => {
    mocks.loadDetails.mockResolvedValueOnce(makeFile());
    mocks.getPreview.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 409,
        data: { detail: { message: 'File preview is locked.' } },
      },
    });

    render(<FileViewer fileId="file-1" onClose={vi.fn()} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('File preview is locked.');
  });

  it('normalizes unknown-shape detail errors when downloading fails', async () => {
    mocks.loadDetails.mockResolvedValueOnce(makeFile());
    mocks.getPreview.mockResolvedValueOnce({ kind: 'text', text: 'hello' } satisfies FilePreview);
    mocks.downloadFile.mockRejectedValueOnce({
      isAxiosError: true,
      response: {
        status: 503,
        data: { detail: { code: 'E_TEMP' } },
      },
    });

    render(<FileViewer fileId="file-1" onClose={vi.fn()} />);
    await waitFor(() => expect(document.querySelector('[data-file-line="1"]')).not.toBeNull());

    fireEvent.click(screen.getByRole('button', { name: /Download/i }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Request failed (503).');
    expect(alert.textContent).not.toContain('[object Object]');
  });
});
