import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  AuthSecretCardWidget,
  InboxStackWidget,
  InlineWidgetHost,
  LiveRunStripWidget,
  SettingsCardWidget,
  Tier2ApprovalCard,
  isAppControlApproval,
  isTerminalRunStatus,
} from '@/components/widgets';
import type { InboxApproval } from '@/context/NotificationsContext';
import { api } from '@/lib/api';
import { normalizeStageTarget } from '@/lib/stage';
import type { InlineWidgetPayload } from '@/lib/uiActions';

function wrap(ui: JSX.Element) {
  return <MemoryRouter>{ui}</MemoryRouter>;
}

function makeApproval(overrides: Partial<InboxApproval> & { categories?: string[] } = {}): InboxApproval & {
  categories?: string[];
} {
  return {
    kind: 'approval',
    source: 'chat',
    id: 'apr-1',
    session_id: 'sess-1',
    agent_name: 'Assistant',
    run_id: '',
    task_id: null,
    step_index: null,
    tool_name: 'manage_settings',
    params: {
      scope: 'assistant.quiet_hours',
      before: '22:00-07:00',
      after: '23:00-06:00',
    },
    risk_level: 'high',
    details: 'Update quiet hours window',
    status: 'pending',
    created_at: '2026-12-26T00:00:00Z',
    task_title: '',
    categories: ['app_control'],
    ...overrides,
  };
}

function setDocumentVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    value: state === 'hidden',
  });
}

describe('AuthSecretCardWidget', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  const providerKeyWidget: InlineWidgetPayload = {
    widget_id: 'w_secret_1',
    kind: 'auth_secret_card',
    title: 'Add OpenAI API key',
    subtitle: 'Stored encrypted on the server.',
    tier: 3,
    can_edit: true,
    stage_link: {
      label: 'Models & Keys',
      route: '/settings/models',
      stage: { kind: 'settings', section: 'models' },
    },
    data: {
      card_kind: 'provider_key_entry',
      direct_to_server: true,
      endpoint: '/api/v1/providers/keys/openai',
      method: 'PUT',
      fields: [
        { name: 'api_key', label: 'API key', type: 'password', required: true },
      ],
    },
  };

  it('masks secret input with safe attributes, show/hide eye toggle, and privacy guarantee', async () => {
    const user = userEvent.setup();
    render(wrap(<AuthSecretCardWidget widget={providerKeyWidget} />));

    expect(screen.getByText('TIER 3 · DIRECT · PRIVATE')).toBeInTheDocument();
    expect(screen.getByText('Zero LLM access')).toBeInTheDocument();
    expect(screen.getByText('Direct to Cognitrix — never shared with agents')).toBeInTheDocument();

    const input = screen.getByLabelText(/API key/i);
    expect(input).toHaveAttribute('type', 'password');
    expect(input).toHaveAttribute('spellcheck', 'false');
    expect(input).toHaveAttribute('autocomplete', 'off');
    expect(input).toHaveAttribute('autocapitalize', 'off');
    expect(input).toHaveAttribute('autocorrect', 'off');

    const toggleBtn = screen.getByRole('button', { name: 'Show secret' });
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');

    await user.click(toggleBtn);
    expect(input).toHaveAttribute('type', 'text');
    const hideBtn = screen.getByRole('button', { name: 'Hide secret' });
    expect(hideBtn).toHaveAttribute('aria-pressed', 'true');

    await user.click(hideBtn);
    expect(input).toHaveAttribute('type', 'password');
  });

  it('submits directly to server and clears secret state on success without writing localStorage', async () => {
    const user = userEvent.setup();
    const requestSpy = vi.spyOn(api, 'request').mockResolvedValueOnce({ data: { ok: true } } as never);
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');

    render(wrap(<AuthSecretCardWidget widget={providerKeyWidget} />));
    const input = screen.getByLabelText(/API key/i);
    await user.type(input, 'sk-live-secret-999');
    await user.click(screen.getByRole('button', { name: 'Save directly' }));

    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/providers/keys/openai',
        method: 'PUT',
        data: { api_key: 'sk-live-secret-999' },
      });
    });

    expect(input).toHaveValue('');
    expect(screen.getByText('Saved directly to Cognitrix.')).toBeInTheDocument();
    expect(setItemSpy).not.toHaveBeenCalled();
  });

  it('clears secret state and re-masks input in finally block when submit fails', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'request').mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 422, data: { detail: 'Invalid API key format' } },
    });

    render(wrap(<AuthSecretCardWidget widget={providerKeyWidget} />));
    const input = screen.getByLabelText(/API key/i);
    await user.click(screen.getByRole('button', { name: 'Show secret' }));
    expect(input).toHaveAttribute('type', 'text');

    await user.type(input, 'sk-bad-secret-value');
    await user.click(screen.getByRole('button', { name: 'Save directly' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid API key format');
    expect(input).toHaveValue('');
    expect(input).toHaveAttribute('type', 'password');
    expect(screen.getByRole('button', { name: 'Show secret' })).toHaveAttribute('aria-pressed', 'false');
    expect(localStorage.length).toBe(0);
  });

  it('renders safety switch handoff without direct POST action when fields are empty', async () => {
    const user = userEvent.setup();
    const onOpenStage = vi.fn();
    const handoffWidget: InlineWidgetPayload = {
      widget_id: 'w_safety_handoff',
      kind: 'auth_secret_card',
      title: 'Auto-approve safety switch',
      tier: 3,
      can_edit: true,
      stage_link: {
        label: 'Open Advanced Settings',
        route: '/settings/advanced',
        stage: { kind: 'settings', section: 'advanced' },
      },
      data: {
        handoff_kind: 'auto_approve',
        endpoint: '/api/v1/settings/app',
        method: 'POST',
        fields: [],
      },
    };

    render(wrap(<AuthSecretCardWidget widget={handoffWidget} onOpenStage={onOpenStage} />));
    expect(screen.getByText('Safety switches must be reviewed and changed directly in Settings.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Continue' })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Open Advanced Settings' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'settings', section: 'advanced' },
      handoffWidget.stage_link,
    );
  });
});

describe('SettingsCardWidget', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('commits live toggle, select, segmented, and number controls directly to server', async () => {
    const user = userEvent.setup();
    const requestSpy = vi.spyOn(api, 'request').mockResolvedValue({ data: { ok: true } } as never);
    const onOpenStage = vi.fn();

    const widget: InlineWidgetPayload = {
      widget_id: 'w_settings_live',
      kind: 'settings_card',
      title: 'Assistant Settings',
      can_edit: true,
      data: {
        section: 'assistant',
        endpoint: '/api/v1/settings/app',
        method: 'PUT',
        controls: [
          { key: 'proactive', label: 'Proactive check-ins', type: 'toggle', value: false },
          {
            key: 'tone',
            label: 'Reply tone',
            type: 'select',
            value: 'balanced',
            endpoint: '/api/v1/assistant/prefs',
            method: 'PATCH',
            options: [
              { value: 'concise', label: 'Concise' },
              { value: 'balanced', label: 'Balanced' },
            ],
          },
          {
            key: 'density',
            label: 'Density',
            type: 'segmented',
            value: 'normal',
            options: [
              { value: 'compact', label: 'Compact' },
              { value: 'normal', label: 'Normal' },
            ],
          },
          {
            key: 'max_steps',
            label: 'Max steps',
            type: 'number',
            value: 8,
            min: 1,
            max: 50,
          },
        ],
      },
    };

    render(wrap(<SettingsCardWidget widget={widget} onOpenStage={onOpenStage} />));

    const toggle = screen.getByLabelText('Proactive check-ins');
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/settings/app',
        method: 'PUT',
        data: { values: { proactive: true } },
      });
    });
    expect(toggle).toBeChecked();

    const select = screen.getByLabelText('Reply tone');
    await user.selectOptions(select, 'concise');
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/assistant/prefs',
        method: 'PATCH',
        data: { tone: 'concise' },
      });
    });
    expect(select).toHaveValue('concise');

    await user.click(screen.getByRole('radio', { name: 'Compact' }));
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/settings/app',
        method: 'PUT',
        data: { values: { density: 'compact' } },
      });
    });
    expect(screen.getByRole('radio', { name: 'Compact' })).toHaveAttribute('aria-checked', 'true');

    const numInput = screen.getByLabelText('Max steps');
    await user.clear(numInput);
    await user.type(numInput, '12');
    await user.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/settings/app',
        method: 'PUT',
        data: { values: { max_steps: 12 } },
      });
    });

    await user.click(screen.getByRole('button', { name: 'Open in Stage' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'settings', section: 'assistant' },
      expect.objectContaining({ label: 'Open in Stage', route: '/settings/assistant' }),
    );
  });

  it('rolls back optimistic value and shows inline error with Retry on API failure', async () => {
    const user = userEvent.setup();
    const requestSpy = vi
      .spyOn(api, 'request')
      .mockRejectedValueOnce({
        isAxiosError: true,
        response: { status: 500, data: { detail: 'Backend unavailable' } },
      })
      .mockResolvedValueOnce({ data: { ok: true } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_settings_fail',
      kind: 'settings_card',
      title: 'Notifications',
      can_edit: true,
      data: {
        endpoint: '/api/v1/settings/app',
        method: 'PUT',
        controls: [
          { key: 'digest', label: 'Daily digest', type: 'toggle', value: false },
        ],
      },
    };

    render(wrap(<SettingsCardWidget widget={widget} />));
    const toggle = screen.getByLabelText('Daily digest');
    await user.click(toggle);

    expect(await screen.findByRole('alert')).toHaveTextContent('Backend unavailable');
    expect(toggle).not.toBeChecked();

    await user.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledTimes(2);
    });
    expect(toggle).toBeChecked();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('locks controls in read-only mode when can_edit is false and performs no mount fetch when controls are empty', () => {
    const getSpy = vi.spyOn(api, 'get');
    const requestSpy = vi.spyOn(api, 'request');

    const lockedWidget: InlineWidgetPayload = {
      widget_id: 'w_settings_locked',
      kind: 'settings_card',
      title: 'Engine settings',
      can_edit: false,
      data: {
        section: 'engine',
        endpoint: '/api/v1/settings/app',
        controls: [
          { key: 'auto_update', label: 'Auto-update', type: 'toggle', value: true },
          {
            key: 'channel',
            label: 'Release channel',
            type: 'select',
            value: 'stable',
            options: ['stable', 'beta'],
          },
        ],
      },
    };

    render(wrap(<SettingsCardWidget widget={lockedWidget} />));
    expect(screen.getByText('Admin only')).toBeInTheDocument();
    expect(screen.getByLabelText('Auto-update')).toBeDisabled();
    expect(screen.getByLabelText('Release channel')).toBeDisabled();

    const emptyWidget: InlineWidgetPayload = {
      widget_id: 'w_settings_empty',
      kind: 'settings_card',
      title: 'Settings: Assistant',
      data: { section: 'assistant', setting_key: 'quiet_hours' },
    };
    render(wrap(<SettingsCardWidget widget={emptyWidget} />));
    expect(screen.getByText('quiet_hours')).toBeInTheDocument();
    expect(getSpy).not.toHaveBeenCalled();
    expect(requestSpy).not.toHaveBeenCalled();
  });
});

describe('Tier2ApprovalCard & isAppControlApproval', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('identifies app_control approvals by category or manage_* app-control tool name', () => {
    expect(isAppControlApproval({ categories: ['app_control'], tool_name: 'custom_tool' })).toBe(true);
    expect(isAppControlApproval({ categories: ['APP_CONTROL'], tool_name: 'anything' })).toBe(true);
    for (const tool of [
      'manage_settings',
      'manage_usage',
      'manage_connections',
      'manage_skills',
      'manage_app_ui',
      'manage_system',
    ]) {
      expect(isAppControlApproval({ tool_name: tool })).toBe(true);
    }
    expect(isAppControlApproval({ tool_name: 'manage-settings' })).toBe(true);
    expect(isAppControlApproval({ tool_name: 'bash', categories: ['shell'] })).toBe(false);
    expect(isAppControlApproval({ tool_name: 'manage_window' })).toBe(false);
    expect(isAppControlApproval(null)).toBe(false);
  });

  it('renders amber warning card with scope/diff and ONLY Approve once + Deny buttons', async () => {
    const user = userEvent.setup();
    const onApprove = vi.fn().mockResolvedValue(undefined);
    const onDeny = vi.fn().mockResolvedValue(undefined);

    const { container } = render(
      <Tier2ApprovalCard
        approval={{
          request_id: 'req-tier2-1',
          tool_name: 'manage_settings',
          agent_name: 'Assistant',
          details: 'Adjust quiet hours',
          categories: ['app_control'],
          params: {
            scope: 'assistant.quiet_hours',
            before: '22:00-07:00',
            after: '23:30-06:30',
          },
        }}
        onApprove={onApprove}
        onDeny={onDeny}
      />,
    );

    const card = container.querySelector('[data-tier="2"]');
    expect(card).not.toBeNull();
    expect(card?.className).toContain('border-l-warn-ink');
    expect(screen.getByText('TIER 2 · PERSON-ONLY APPROVAL')).toBeInTheDocument();
    expect(screen.getByText('Auto-reviewer disabled')).toBeInTheDocument();
    expect(screen.getByText(/assistant\.quiet_hours/)).toBeInTheDocument();
    expect(screen.getByText(/− Current: 22:00-07:00/)).toBeInTheDocument();
    expect(screen.getByText(/\+ Proposed: 23:30-06:30/)).toBeInTheDocument();

    const buttons = screen.getAllByRole('button');
    expect(buttons).toHaveLength(2);
    expect(buttons.map((b) => b.textContent?.trim())).toEqual(['Approve once', 'Deny']);
    expect(screen.queryByRole('button', { name: /Approve for session/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /Always allow/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /Allow all/i })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    await waitFor(() => {
      expect(onApprove).toHaveBeenCalledWith('req-tier2-1');
    });
    expect(screen.getByRole('status')).toHaveAttribute('data-settled', 'approved');
  });

  it('handles answering disabled state, error text, and all settled states', () => {
    const { rerender } = render(
      <Tier2ApprovalCard
        approval={{
          request_id: 'req-tier2-2',
          tool_name: 'manage_connections',
          details: 'Scope: mcp.github; Changes: disabled -> enabled',
        }}
        answering
        error="Temporary network failure"
        onApprove={vi.fn()}
        onDeny={vi.fn()}
      />,
    );

    expect(screen.getByRole('button', { name: 'Approve once' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Deny' })).toBeDisabled();
    expect(screen.getByText('Temporary network failure')).toBeInTheDocument();
    expect(screen.getByText(/− Current: disabled/)).toBeInTheDocument();
    expect(screen.getByText(/\+ Proposed: enabled/)).toBeInTheDocument();

    for (const [state, label] of [
      ['approved', '✓ Approved · Change applied'],
      ['denied', '✕ Denied · No changes made'],
      ['expired', 'Request expired'],
      ['resolved_elsewhere', 'Resolved on another device'],
    ] as const) {
      rerender(
        <Tier2ApprovalCard
          approval={{ request_id: 'req-tier2-2', tool_name: 'manage_connections' }}
          settledState={state}
          onApprove={vi.fn()}
          onDeny={vi.fn()}
        />,
      );
      const pill = screen.getByRole('status');
      expect(pill).toHaveAttribute('data-settled', state);
      expect(pill).toHaveTextContent(label);
      expect(screen.queryByRole('button')).toBeNull();
    }
  });
});

describe('InboxStackWidget', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('deduplicates activeApprovalIds and renders app_control approvals with Approve once + Deny only', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);
    const onOpenStage = vi.fn();

    const activeApproval = makeApproval({ id: 'apr-live', details: 'Already rendered in turn' });
    const queuedApproval = makeApproval({
      id: 'apr-queued',
      tool_name: 'manage_system',
      details: 'Restart engine helper',
      params: { scope: 'engine', before: 'idle', after: 'restarting' },
    });

    const widget: InlineWidgetPayload = {
      widget_id: 'w_inbox_1',
      kind: 'inbox_stack',
      title: 'Pending approvals',
      can_edit: true,
      data: { items: [activeApproval, queuedApproval] },
    };

    render(
      wrap(
        <InboxStackWidget
          widget={widget}
          onOpenStage={onOpenStage}
          activeApprovalIds={new Set(['apr-live'])}
        />,
      ),
    );

    expect(screen.queryByText('Already rendered in turn')).toBeNull();
    expect(screen.getByText('Restart engine helper')).toBeInTheDocument();

    expect(screen.getByRole('button', { name: 'Approve once' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Deny' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Approve for session/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /Always allow/i })).toBeNull();

    await user.click(screen.getByRole('button', { name: 'Open Inbox' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'inbox' },
      expect.objectContaining({ label: 'Open Inbox', route: '/inbox' }),
    );

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/agents/approval', {
        request_id: 'apr-queued',
        approved: true,
      });
    });
    expect(await screen.findByText('✓ All caught up · 1 answered')).toBeInTheDocument();
  });

  it('supports string[] activeApprovalIds and handles 409/404 resolved_elsewhere and 410 expired states', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'post').mockImplementation(async (url, body) => {
      if (url === '/agents/approval/seen') return { data: { ok: true } } as never;
      const reqId = (body as { request_id?: string })?.request_id;
      if (reqId === 'apr-409') {
        throw { response: { status: 409 } };
      }
      if (reqId === 'apr-410') {
        throw { response: { status: 410 } };
      }
      return { data: { ok: true } } as never;
    });

    const widget: InlineWidgetPayload = {
      widget_id: 'w_inbox_settled',
      kind: 'inbox_stack',
      can_edit: true,
      data: {
        items: [
          makeApproval({ id: 'apr-dup', details: 'Duplicate item' }),
          makeApproval({ id: 'apr-409', details: 'Resolved elsewhere item' }),
          makeApproval({ id: 'apr-410', details: 'Expired item' }),
        ],
      },
    };

    render(wrap(<InboxStackWidget widget={widget} activeApprovalIds={['apr-dup']} />));
    expect(screen.queryByText('Duplicate item')).toBeNull();
    expect(screen.getByText('Resolved elsewhere item')).toBeInTheDocument();
    expect(screen.getByText('Expired item')).toBeInTheDocument();

    const approveButtons = screen.getAllByRole('button', { name: 'Approve once' });
    expect(approveButtons).toHaveLength(2);

    await user.click(approveButtons[0]);
    expect(await screen.findByText('Resolved on another device')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    expect(await screen.findByText('Request expired')).toBeInTheDocument();
  });
});

describe('LiveRunStripWidget', () => {
  beforeEach(() => {
    setDocumentVisibility('visible');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    setDocumentVisibility('visible');
  });

  it('recognizes all canonical terminal statuses via isTerminalRunStatus', () => {
    for (const s of [
      'completed',
      'done',
      'failed',
      'error',
      'stopped',
      'cancelled',
      'canceled',
      'ended',
      'partial_failed',
      'asleep',
    ]) {
      expect(isTerminalRunStatus(s)).toBe(true);
    }
    expect(isTerminalRunStatus('running')).toBe(false);
    expect(isTerminalRunStatus('queued')).toBe(false);
    expect(isTerminalRunStatus('')).toBe(false);
  });

  it('polls while running, pauses when document.visibilityState is hidden, resumes on visible, and stops on terminal status', async () => {
    vi.useFakeTimers();

    const getSpy = vi
      .spyOn(api, 'get')
      .mockResolvedValueOnce({
        data: { status: 'running', ledger: { total: 4, done: 2, failed: 0, stopped: 0 } },
      } as never)
      .mockResolvedValueOnce({
        data: { status: 'completed', ledger: { total: 4, done: 4, failed: 0, stopped: 0 } },
      } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_live_swarm',
      kind: 'live_run_strip',
      title: 'Release audit swarm',
      data: {
        entity_kind: 'swarm',
        swarm_id: 'sw-42',
        status: 'running',
        ledger: { total: 4, done: 1, failed: 0, stopped: 0 },
      },
    };

    render(wrap(<LiveRunStripWidget widget={widget} />));
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '25');

    // First poll tick at 2.5s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(getSpy).toHaveBeenCalledWith('/swarms/sw-42');
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '50');

    // Switch tab to hidden -> polling must pause completely.
    act(() => {
      setDocumentVisibility('hidden');
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(7500);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);

    // Switch tab back to visible -> polling resumes and transitions to terminal completed.
    act(() => {
      setDocumentVisibility('visible');
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByText('completed')).toBeInTheDocument();
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100');

    // Terminal status must stop polling permanently.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
  });

  it('triggers cancel endpoint on Stop, preserves task runId in normalized StageTarget, and uses 44px mobile touch targets', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({ data: { status: 'cancelled' } } as never);
    const onOpenStage = vi.fn();

    const widget: InlineWidgetPayload = {
      widget_id: 'w_live_task',
      kind: 'live_run_strip',
      title: 'Nightly report',
      can_edit: true,
      data: {
        entity_kind: 'task_run',
        task_id: 'task-9',
        run_id: 'run-77',
        status: 'running',
        plan: [
          { status: 'done' },
          { status: 'running' },
        ],
      },
    };

    render(wrap(<LiveRunStripWidget widget={widget} onOpenStage={onOpenStage} />));

    const openBtn = screen.getByRole('button', { name: 'Open in Stage' });
    const stopBtn = screen.getByRole('button', { name: 'Stop' });

    expect(openBtn.className).toContain('min-h-[44px]');
    expect(openBtn.className).toContain('sm:min-h-0');
    expect(stopBtn.className).toContain('min-h-[44px]');
    expect(stopBtn.className).toContain('sm:min-h-0');

    await user.click(openBtn);
    expect(onOpenStage).toHaveBeenCalledTimes(1);
    const [stagePayload] = onOpenStage.mock.calls[0];
    expect(normalizeStageTarget(stagePayload)).toEqual({
      kind: 'task',
      id: 'task-9',
      runId: 'run-77',
    });

    await user.click(stopBtn);
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel');
    });
    expect(screen.getByText('cancelled')).toBeInTheDocument();
    expect(stopBtn).toBeDisabled();
  });
});

describe('InlineWidgetHost', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('dispatches all four canonical widget kinds', () => {
    vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);

    const { container, rerender } = render(
      wrap(
        <InlineWidgetHost
          widget={{
            widget_id: 'host-auth',
            kind: 'auth_secret_card',
            title: 'Auth card',
            data: { fields: [] },
          }}
        />,
      ),
    );
    expect(container.querySelector('[data-widget-kind="auth_secret_card"]')).not.toBeNull();

    rerender(
      wrap(
        <InlineWidgetHost
          widget={{
            widget_id: 'host-settings',
            kind: 'settings_card',
            title: 'Settings card',
            data: { section: 'appearance' },
          }}
        />,
      ),
    );
    expect(container.querySelector('[data-widget-kind="settings_card"]')).not.toBeNull();

    rerender(
      wrap(
        <InlineWidgetHost
          widget={{
            widget_id: 'host-inbox',
            kind: 'inbox_stack',
            title: 'Inbox stack',
            data: { items: [] },
          }}
        />,
      ),
    );
    expect(container.querySelector('[data-widget-kind="inbox_stack"]')).not.toBeNull();

    rerender(
      wrap(
        <InlineWidgetHost
          widget={{
            widget_id: 'host-live',
            kind: 'live_run_strip',
            title: 'Live strip',
            data: { entity_kind: 'swarm', swarm_id: 'sw-1', status: 'completed' },
          }}
        />,
      ),
    );
    expect(container.querySelector('[data-widget-kind="live_run_strip"]')).not.toBeNull();
  });

  it('renders a safe generic fallback for unknown widget kinds and blocks unsafe routes', async () => {
    const user = userEvent.setup();
    const onOpenStage = vi.fn();

    const unknownWidget = {
      widget_id: 'host-unknown',
      kind: 'future_custom_widget',
      title: 'Custom panel',
      subtitle: 'Graceful fallback view',
      data: { note: 'Read-only summary' },
      stage_link: {
        label: 'Open fallback',
        route: '/settings/account',
        stage: { kind: 'settings', section: 'account' },
      },
    } as unknown as InlineWidgetPayload;

    const { container, rerender } = render(
      wrap(<InlineWidgetHost widget={unknownWidget} onOpenStage={onOpenStage} />),
    );

    expect(container.querySelector('[data-widget-kind="future_custom_widget"]')).not.toBeNull();
    expect(screen.getByText('Custom panel')).toBeInTheDocument();
    expect(screen.getByText('Graceful fallback view')).toBeInTheDocument();
    expect(screen.getByText('Read-only summary')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Open fallback' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'settings', section: 'account' },
      unknownWidget.stage_link,
    );

    const unsafeLinkWidget = {
      widget_id: 'host-unsafe',
      kind: 'future_custom_widget',
      title: 'Unsafe link card',
      stage_link: {
        label: 'Malicious',
        route: 'javascript:alert(1)',
      },
    } as unknown as InlineWidgetPayload;

    rerender(wrap(<InlineWidgetHost widget={unsafeLinkWidget} />));
    expect(screen.queryByRole('link', { name: 'Malicious' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Malicious' })).toBeNull();
  });

  it('does not falsely settle Tier2ApprovalCard when autoSettle is false and parent reports answerError', async () => {
    const user = userEvent.setup();
    const onApprove = vi.fn().mockResolvedValue(undefined);
    const onDeny = vi.fn().mockResolvedValue(undefined);

    const approval = {
      request_id: 'apr-fail-1',
      tool_name: 'manage_settings',
      categories: ['app_control'],
      details: 'scope: voice; auto_read: false -> true',
    };

    const { rerender } = render(
      wrap(
        <Tier2ApprovalCard
          approval={approval}
          autoSettle={false}
          onApprove={onApprove}
          onDeny={onDeny}
        />,
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    expect(onApprove).toHaveBeenCalledWith('apr-fail-1');
    expect(screen.queryByText(/Approved · Change applied/i)).toBeNull();

    rerender(
      wrap(
        <Tier2ApprovalCard
          approval={{ ...approval, answerError: 'Server returned 500' }}
          autoSettle={false}
          onApprove={onApprove}
          onDeny={onDeny}
        />,
      ),
    );

    expect(screen.getByText('Server returned 500')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Approve once' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Deny' })).toBeEnabled();
  });
});
