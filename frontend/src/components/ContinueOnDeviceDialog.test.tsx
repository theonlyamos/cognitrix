import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import axios from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ContinueOnDeviceDialog from './ContinueOnDeviceDialog';
import type { HandoffInspectResult, HandoffTransfer, SyncDevice } from '@/lib/syncDevices';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet, post: apiPost, put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const DEVICES: SyncDevice[] = [
  {
    id: 'laptop',
    name: 'Laptop',
    platform: 'darwin',
    version: '1.0',
    added_at: null,
    removed_at: null,
    this: true,
    online: true,
    synced_at: null,
    route: '',
    error: '',
    to_send: 0,
  },
  {
    id: 'desktop',
    name: 'Workstation',
    platform: 'linux',
    version: '1.0',
    added_at: null,
    removed_at: null,
    this: false,
    online: true,
    supports_calls: true,
    synced_at: null,
    route: '',
    error: '',
    to_send: 0,
  },
  {
    id: 'mini',
    name: 'Mac Mini',
    platform: 'darwin',
    version: '1.0',
    added_at: null,
    removed_at: null,
    this: false,
    online: false,
    synced_at: null,
    route: '',
    error: '',
    to_send: 0,
  },
];

function makeInspect(overrides: Partial<HandoffInspectResult> = {}): HandoffInspectResult {
  return {
    session_id: 'chat-1',
    this_device: { id: 'laptop', name: 'Laptop' },
    devices: [
      { id: 'desktop', name: 'Workstation', platform: 'linux', online: true, supports_calls: true },
      { id: 'mini', name: 'Mac Mini', platform: 'darwin', online: false, supports_calls: null },
    ],
    source_candidates: ['/Users/me/app'],
    source: {
      path: '/Users/me/app',
      repo: { name: 'app', origin_url: 'https://github.com/me/app.git', origin_canonical: 'github.com/me/app', root_commits: ['a'.repeat(40)] },
      branch: 'feature/handoff',
      head_sha: 'b'.repeat(40),
      base_head_sha: 'a'.repeat(40),
      commit_count: 2,
      commits: [{ sha: 'b'.repeat(40), subject: 'Implement handoff' }],
      staged: [{ path: 'src/a.ts', status: 'M' }],
      unstaged: [{ path: 'src/b.ts', status: 'M' }],
      untracked: [{ path: 'notes.md', size: 120 }],
      excluded_secrets: [{ path: '.env', reason: 'dotenv', scope: 'untracked', size: 42 }],
      include_secrets: false,
      estimated_bytes: 2048,
      ready: true,
      blockers: [],
    },
    target_device: 'desktop',
    target: {
      device_id: 'desktop',
      device_name: 'Workstation',
      target: {
        path: '/home/me/app',
        exists: true,
        is_git_repo: true,
        clean: true,
        repo_matches: true,
        current_branch: 'main',
        ready: true,
        blockers: [],
      },
      candidates: [],
    },
    ...overrides,
  };
}

describe('ContinueOnDeviceDialog', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
  });

  it('inspects source/target, warns about excluded secrets, and transfers with options', async () => {
    const inspect = makeInspect();
    apiGet.mockResolvedValue({ data: inspect });

    let finishTransfer!: (value: { data: HandoffTransfer }) => void;
    apiPost.mockImplementation(() => new Promise((resolve) => { finishTransfer = resolve; }));

    const onClose = vi.fn();
    const onTransferred = vi.fn();

    render(
      <ContinueOnDeviceDialog
        sessionId="chat-1"
        devices={DEVICES}
        onClose={onClose}
        onTransferred={onTransferred}
      />,
    );

    expect(await screen.findByText('Branch: feature/handoff')).toBeInTheDocument();
    expect(screen.getByText('2 commits')).toBeInTheDocument();
    expect(screen.getByText('1 staged')).toBeInTheDocument();
    expect(screen.getByText('1 unstaged')).toBeInTheDocument();
    expect(screen.getByText('1 untracked')).toBeInTheDocument();
    expect(screen.getByText(/1 sensitive file\(s\) excluded by default: \.env/)).toBeInTheDocument();
    expect(screen.getByText('Clean checkout on main — ready to receive.')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Mac Mini/ })).toBeDisabled();

    // Opt into stashing on sender after confirmed apply
    await userEvent.click(screen.getByLabelText(/Stash uncommitted changes here after transfer succeeds/));

    const transferBtn = screen.getByRole('button', { name: 'Transfer to Workstation' });
    expect(transferBtn).toBeEnabled();
    await userEvent.click(transferBtn);

    expect(await screen.findByText('Transferring working state to Workstation…')).toBeInTheDocument();
    expect(apiPost).toHaveBeenCalledWith('/devices/chats/chat-1/handoff', {
      target_device: 'desktop',
      source_path: '/Users/me/app',
      target_path: '/home/me/app',
      include_secrets: false,
      stash_on_sender: true,
      switch_thread: true,
    });

    const completed: HandoffTransfer = {
      id: 'h-1',
      session_id: 'chat-1',
      source_device: 'laptop',
      target_device: 'desktop',
      target_device_name: 'Workstation',
      source_path: '/Users/me/app',
      target_path: '/home/me/app',
      status: 'completed',
      stage: 'completed',
      created_at: '2026-12-16T14:00:00Z',
      completed_at: '2026-12-16T14:00:02Z',
      include_secrets: false,
      stash_on_sender: true,
      switch_thread: true,
      excluded_secrets: [{ path: '.env', reason: 'dotenv', scope: 'untracked', size: 42 }],
      applied: {
        ok: true,
        target_path: '/home/me/app',
        branch: 'feature/handoff',
        head_sha: 'b'.repeat(40),
        commit_count: 2,
        staged_count: 1,
        unstaged_count: 1,
        untracked_count: 1,
      },
      stashed: true,
      stash_ref: 'stash@{0}',
      stash_note: 'stashed',
      thread_switched: true,
      error_code: '',
      error: '',
    };
    finishTransfer({ data: completed });

    expect(await screen.findByText('Ready to continue on Workstation')).toBeInTheDocument();
    expect(screen.getByText(/Applied branch feature\/handoff on Workstation/)).toBeInTheDocument();
    expect(screen.getByText('Local changes stashed as stash@{0}.')).toBeInTheDocument();
    expect(screen.getByText('1 sensitive file(s) stayed on this machine.')).toBeInTheDocument();
    expect(screen.getByText('This chat is now set to run on Workstation.')).toBeInTheDocument();
    expect(onTransferred).toHaveBeenCalledWith(completed);

    await userEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('re-inspects with include_secrets warning when toggled', async () => {
    apiGet.mockImplementation(async (_url: string, opts?: { params?: { include_secrets?: boolean } }) => ({
      data: makeInspect({
        source: {
          ...makeInspect().source!,
          include_secrets: !!opts?.params?.include_secrets,
          excluded_secrets: opts?.params?.include_secrets ? [] : [{ path: '.env', reason: 'dotenv' }],
        },
      }),
    }));

    render(<ContinueOnDeviceDialog sessionId="chat-1" devices={DEVICES} onClose={vi.fn()} />);
    await screen.findByText('Branch: feature/handoff');

    await userEvent.click(screen.getByLabelText(/Include sensitive files/));
    expect(screen.getByText(/Sensitive files will be encrypted in transit/)).toBeInTheDocument();
    await waitFor(() => {
      expect(apiGet).toHaveBeenLastCalledWith(
        '/devices/chats/chat-1/handoff/inspect',
        expect.objectContaining({ params: expect.objectContaining({ include_secrets: true }) }),
      );
    });
  });

  it('blocks transfer on dirty target and displays transfer errors clearly', async () => {
    apiGet.mockResolvedValue({
      data: makeInspect({
        target: {
          device_id: 'desktop',
          device_name: 'Workstation',
          target: {
            path: '/home/me/app',
            exists: true,
            is_git_repo: true,
            clean: false,
            repo_matches: true,
            current_branch: 'main',
            ready: false,
            blockers: [{ code: 'target_dirty', message: 'Target checkout has uncommitted or untracked changes (wip.py).' }],
          },
          candidates: [],
        },
      }),
    });

    const { rerender } = render(<ContinueOnDeviceDialog sessionId="chat-1" devices={DEVICES} onClose={vi.fn()} />);
    expect(await screen.findByText(/Target checkout has uncommitted or untracked changes/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Transfer to Workstation' })).toBeDisabled();

    // Now test a server-side 409 error during POST transfer
    apiGet.mockResolvedValue({ data: makeInspect() });
    const err = new axios.AxiosError(
      'Conflict',
      'ERR_BAD_REQUEST',
      undefined,
      undefined,
      { status: 409, statusText: 'Conflict', headers: {}, config: {} as never, data: { detail: 'Target branch has diverged.' } },
    );
    apiPost.mockRejectedValue(err);

    rerender(<ContinueOnDeviceDialog sessionId="chat-2" devices={DEVICES} onClose={vi.fn()} />);
    const btn = await screen.findByRole('button', { name: 'Transfer to Workstation' });
    await waitFor(() => expect(btn).toBeEnabled());
    await userEvent.click(btn);
    expect(await screen.findByText('Target branch has diverged.')).toBeInTheDocument();
  });

  it('surfaces stash_note warning when stash_on_sender was requested but stashing failed', async () => {
    apiGet.mockResolvedValue({ data: makeInspect() });
    const completedWithStashErr: HandoffTransfer = {
      id: 'h-stash-fail',
      session_id: 'chat-1',
      source_device: 'laptop',
      target_device: 'desktop',
      target_device_name: 'Workstation',
      source_path: '/Users/me/app',
      target_path: '/home/me/app',
      status: 'completed',
      stage: 'completed',
      created_at: '2026-12-16T14:00:00Z',
      completed_at: '2026-12-16T14:00:02Z',
      include_secrets: false,
      stash_on_sender: true,
      switch_thread: true,
      excluded_secrets: [],
      applied: {
        ok: true,
        target_path: '/home/me/app',
        branch: 'feature/handoff',
        head_sha: 'b'.repeat(40),
        commit_count: 1,
        staged_count: 1,
        unstaged_count: 0,
        untracked_count: 0,
      },
      stashed: false,
      stash_ref: '',
      stash_note: 'Could not stash sender changes: index.lock exists',
      thread_switched: true,
      error_code: '',
      error: '',
    };
    apiPost.mockResolvedValue({ data: completedWithStashErr });

    render(<ContinueOnDeviceDialog sessionId="chat-1" devices={DEVICES} onClose={vi.fn()} />);
    await screen.findByText('Branch: feature/handoff');
    await userEvent.click(screen.getByLabelText(/Stash uncommitted changes here after transfer succeeds/));
    await userEvent.click(screen.getByRole('button', { name: 'Transfer to Workstation' }));

    expect(await screen.findByText('Ready to continue on Workstation')).toBeInTheDocument();
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('Local changes stayed on this machine: Could not stash sender changes: index.lock exists');
    expect(screen.queryByText(/Local changes stashed as/)).not.toBeInTheDocument();
  });
});
