import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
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
  resolveSafeApiEndpoint,
} from '@/components/widgets';
import type { InboxApproval, InboxQuestion } from '@/context/NotificationsContext';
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
    // notifyVoiceSettingsChanged() may write only its non-secret timestamp key; secrets must never touch localStorage.
    for (const [key, val] of setItemSpy.mock.calls) {
      expect(key).toBe('cognitrix:voice-settings-updated');
      expect(String(val)).toMatch(/^\d+$/);
      expect(String(val)).not.toContain('sk-live-secret-999');
    }
    expect(JSON.stringify(Object.entries(localStorage))).not.toContain('sk-live-secret-999');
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

  it('computes pair-code expiry from numeric expires_in, counts down, shows Generate new code, and cleans up copy timer on unmount', async () => {
    vi.useFakeTimers();
    const requestSpy = vi
      .spyOn(api, 'request')
      .mockResolvedValueOnce({ data: { code: 'PAIR-1234', expires_in: 3 } } as never)
      .mockResolvedValueOnce({ data: { code: 'PAIR-5678', expires_in: 30 } } as never);

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    const pairWidget: InlineWidgetPayload = {
      widget_id: 'w_pair_expiry',
      kind: 'auth_secret_card',
      title: 'Pair a new device',
      tier: 3,
      can_edit: true,
      data: {
        card_kind: 'pair_new_device',
        endpoint: '/api/v1/devices/pair-code',
        method: 'POST',
        fields: [],
      },
    };

    const { unmount } = render(wrap(<AuthSecretCardWidget widget={pairWidget} />));

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Generate pairing code' }));
      await Promise.resolve();
    });

    expect(screen.getByText('PAIR-1234')).toBeInTheDocument();
    expect(screen.getByText('Expires in 3s')).toBeInTheDocument();

    // Click Copy and unmount before 1500ms timeout fires; timer should be cleared cleanly.
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith('PAIR-1234');
    expect(screen.getByText('Copied')).toBeInTheDocument();

    // Advance past 3s expiry -> shows "Code expired" and "Generate new code".
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100);
    });
    expect(screen.getByText('Code expired')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Generate new code' })).toBeInTheDocument();

    // Regenerate new code.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Generate new code' }));
      await Promise.resolve();
    });
    expect(requestSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByText('PAIR-5678')).toBeInTheDocument();
    expect(screen.getByText('Expires in 30s')).toBeInTheDocument();

    // Trigger another copy timer then unmount immediately to verify clearTimeout runs.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
      await Promise.resolve();
    });
    clearTimeoutSpy.mockClear();
    unmount();
    expect(clearTimeoutSpy).toHaveBeenCalled();
    vi.useRealTimers();
  });

  it('enforces explicit endpoint allowlist in resolveSafeApiEndpoint', () => {
    expect(resolveSafeApiEndpoint('/api/v1/providers/keys/openai')).toBe('/providers/keys/openai');
    expect(resolveSafeApiEndpoint('/api/v1/providers/chatgpt/plan/sign-in')).toBe('/providers/chatgpt/plan/sign-in');
    expect(resolveSafeApiEndpoint('/api/v1/settings/app')).toBe('/settings/app');
    expect(resolveSafeApiEndpoint('/api/v1/audio/settings')).toBe('/audio/settings');
    expect(resolveSafeApiEndpoint('/api/v1/tailscale/connect')).toBe('/tailscale/connect');
    expect(resolveSafeApiEndpoint('/api/v1/devices/pair-code')).toBe('/devices/pair-code');
    expect(resolveSafeApiEndpoint('/api/v1/mcp/servers/s1')).toBe('/mcp/servers/s1');
    expect(resolveSafeApiEndpoint('/api/v1/channels/slack')).toBe('/channels/slack');
    expect(resolveSafeApiEndpoint('/api/v1/credentials')).toBe('/credentials');

    // Disallowed prefixes and prefix-confusion paths must be rejected.
    expect(resolveSafeApiEndpoint('/api/v1/admin/users')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/agents/approval')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/tailscale-evil/connect')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/providers/keys/')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/credentials-extra')).toBeNull();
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
            endpoint: '/api/v1/audio/settings',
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
        url: '/audio/settings',
        method: 'PATCH',
        data: { tone: 'concise' },
      });
    });
    expect(select).toHaveValue('concise');

    // Verify radiogroup uses aria-labelledby (no <label htmlFor> targeting a div).
    const radiogroup = screen.getByRole('radiogroup', { name: 'Density' });
    expect(radiogroup).toHaveAttribute('aria-labelledby');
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
    const callsBeforeNum = requestSpy.mock.calls.length;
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
    // Blur + Apply click must be deduplicated into a single API request.
    expect(requestSpy.mock.calls.length - callsBeforeNum).toBe(1);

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

  it('reverts control values on Undo and resets undoState on a subsequent non-undoable edit', async () => {
    const user = userEvent.setup();
    const requestSpy = vi
      .spyOn(api, 'request')
      .mockResolvedValueOnce({ data: { ok: true, undo_id: 'undo-42' } } as never)
      .mockResolvedValueOnce({ data: { ok: true } } as never);
    const postSpy = vi
      .spyOn(api, 'post')
      .mockResolvedValueOnce({ data: { status: 'undone', undone: true, undo_id: 'undo-42' } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_settings_undo',
      kind: 'settings_card',
      title: 'Assistant',
      can_edit: true,
      data: {
        endpoint: '/api/v1/settings/app',
        method: 'PUT',
        controls: [
          { key: 'proactive', label: 'Proactive check-ins', type: 'toggle', value: false },
        ],
      },
    };

    render(wrap(<SettingsCardWidget widget={widget} />));
    const toggle = screen.getByLabelText('Proactive check-ins');
    expect(toggle).not.toBeChecked();

    await user.click(toggle);
    await waitFor(() => expect(toggle).toBeChecked());
    const undoBtn = await screen.findByRole('button', { name: 'Undo' });

    await user.click(undoBtn);
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/app-control/undo/undo-42', {});
    });
    expect(toggle).not.toBeChecked();
    expect(screen.getByText('Undone')).toBeInTheDocument();

    // Subsequent edit without undo_id must clear "Undone" badge and activeUndoId.
    await user.click(toggle);
    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledTimes(2);
    });
    expect(toggle).toBeChecked();
    expect(screen.queryByText('Undone')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();
  });

  it('blocks overlapping requests with in-flight guard and validates numeric min/max bounds', async () => {
    const user = userEvent.setup();
    let resolveFirst!: (val: unknown) => void;
    const firstPromise = new Promise((resolve) => {
      resolveFirst = resolve;
    });
    const requestSpy = vi.spyOn(api, 'request').mockReturnValueOnce(firstPromise as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_settings_guard',
      kind: 'settings_card',
      title: 'Limits',
      can_edit: true,
      data: {
        endpoint: '/api/v1/settings/app',
        method: 'PUT',
        controls: [
          { key: 'a', label: 'Toggle A', type: 'toggle', value: false },
          { key: 'b', label: 'Toggle B', type: 'toggle', value: false },
          { key: 'max_steps', label: 'Max steps', type: 'number', value: 10, min: 1, max: 50 },
        ],
      },
    };

    render(wrap(<SettingsCardWidget widget={widget} />));
    const toggleA = screen.getByLabelText('Toggle A');
    const toggleB = screen.getByLabelText('Toggle B');

    fireEvent.click(toggleA);
    fireEvent.click(toggleB);
    expect(requestSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveFirst({ data: { ok: true } });
      await firstPromise;
    });

    // Out-of-range numeric values must show inline error and not call API.
    const numInput = screen.getByLabelText('Max steps');
    await user.clear(numInput);
    await user.type(numInput, '999');
    await user.click(screen.getByRole('button', { name: 'Apply' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Max steps must be at most 50.');
    expect(requestSpy).toHaveBeenCalledTimes(1);

    await user.clear(numInput);
    await user.type(numInput, '0');
    await user.click(screen.getByRole('button', { name: 'Apply' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Max steps must be at least 1.');
    expect(requestSpy).toHaveBeenCalledTimes(1);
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

  it('keeps chat approval open with inline error on HTTP 409, while settling task approval 409 as resolved_elsewhere', async () => {
    const user = userEvent.setup();
    const err409 = {
      isAxiosError: true,
      response: { status: 409, data: { detail: 'Open this chat on Laptop to answer.' } },
    };

    const { rerender } = render(
      <Tier2ApprovalCard
        approval={{
          request_id: 'req-chat-409',
          tool_name: 'manage_settings',
          source: 'chat',
        }}
        onApprove={vi.fn().mockRejectedValueOnce(err409)}
        onDeny={vi.fn()}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    expect(await screen.findByText('Open this chat on Laptop to answer.')).toBeInTheDocument();
    expect(screen.queryByText('Resolved on another device')).toBeNull();
    expect(screen.getByRole('button', { name: 'Approve once' })).toBeEnabled();

    rerender(
      <Tier2ApprovalCard
        approval={{
          request_id: 'req-task-409',
          tool_name: 'manage_settings',
          source: 'task',
        }}
        onApprove={vi.fn().mockRejectedValueOnce(err409)}
        onDeny={vi.fn()}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Approve once' }));
    expect(await screen.findByText('Resolved on another device')).toBeInTheDocument();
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

  it('supports string[] activeApprovalIds and handles 404/task-409 resolved_elsewhere, 410 expired, and chat-409 inline error', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockImplementation(async (url, body) => {
      if (url === '/agents/approval/seen') return { data: { ok: true } } as never;
      if (url === '/tasks/task-1/runs/run-1/approvals/apr-task-409') {
        throw { response: { status: 409 } };
      }
      const reqId = (body as { request_id?: string })?.request_id;
      if (reqId === 'apr-chat-409') {
        throw {
          isAxiosError: true,
          response: { status: 409, data: { detail: 'Open this chat on Work Mac to answer.' } },
        };
      }
      if (reqId === 'apr-404') {
        throw { response: { status: 404 } };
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
          makeApproval({
            id: 'apr-task-409',
            source: 'task',
            task_id: 'task-1',
            run_id: 'run-1',
            details: 'Task resolved elsewhere item',
          }),
          makeApproval({ id: 'apr-chat-409', source: 'chat', details: 'Chat device-locked 409 item' }),
          makeApproval({ id: 'apr-404', source: 'chat', details: 'Chat 404 item' }),
          makeApproval({ id: 'apr-410', source: 'chat', details: 'Expired item' }),
        ],
      },
    };

    render(wrap(<InboxStackWidget widget={widget} activeApprovalIds={['apr-dup']} />));
    expect(screen.queryByText('Duplicate item')).toBeNull();
    expect(screen.getByTestId('inbox-pending-count')).toHaveTextContent('4');

    // /agents/approval/seen must only be posted for chat approvals, never for task approvals.
    await waitFor(() => {
      const seenIds = postSpy.mock.calls
        .filter(([u]) => u === '/agents/approval/seen')
        .map(([, b]) => (b as { request_id?: string })?.request_id);
      expect(seenIds).toEqual(['apr-chat-409', 'apr-404', 'apr-410']);
    });

    const approveButtons = screen.getAllByRole('button', { name: 'Approve once' });
    expect(approveButtons).toHaveLength(4);

    // 1. Task 409 settles as resolved_elsewhere and decrements pending badge count.
    await user.click(approveButtons[0]);
    expect(await screen.findByText('Resolved on another device')).toBeInTheDocument();
    expect(screen.getByTestId('inbox-pending-count')).toHaveTextContent('3');

    // 2. Chat 409 stays unsettled with inline error and keeps pending badge count at 3.
    await user.click(screen.getAllByRole('button', { name: 'Approve once' })[0]);
    expect(await screen.findByText('Open this chat on Work Mac to answer.')).toBeInTheDocument();
    expect(screen.getByTestId('inbox-pending-count')).toHaveTextContent('3');

    // 3. Chat 404 settles as resolved_elsewhere and decrements badge to 2.
    await user.click(screen.getAllByRole('button', { name: 'Approve once' })[1]);
    await waitFor(() => {
      expect(screen.getAllByText('Resolved on another device')).toHaveLength(2);
    });
    expect(screen.getByTestId('inbox-pending-count')).toHaveTextContent('2');

    // 4. Chat 410 settles as expired and decrements badge to 1 (the unsettled chat-409 item).
    await user.click(screen.getAllByRole('button', { name: 'Approve once' })[1]);
    expect(await screen.findByText('Request expired')).toBeInTheDocument();
    expect(screen.getByTestId('inbox-pending-count')).toHaveTextContent('1');
  });

  it('routes q.secret sign-in questions directly to /credentials/requests/{id} with masked inputs and never /agents/question', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: { saved: true } } as never);

    const tokenSecretQuestion: InboxQuestion = {
      kind: 'question',
      id: 'q-secret-tok',
      session_id: 's1',
      stream_id: 'st1',
      agent_name: 'Assistant',
      created_at: null,
      question: {
        request_id: 'q-secret-tok',
        prompt: 'Provide GitHub API token',
        allow_free_text: true,
        secret: {
          name: 'github_token',
          kind: 'token',
          hosts: ['api.github.com'],
          hint: 'Personal access token with repo scope',
        },
      },
    };

    const basicSecretQuestion: InboxQuestion = {
      kind: 'question',
      id: 'q-secret-basic',
      session_id: 's1',
      stream_id: 'st2',
      agent_name: 'Assistant',
      created_at: null,
      question: {
        request_id: 'q-secret-basic',
        prompt: 'Provide Jira basic sign-in',
        allow_free_text: true,
        secret: {
          name: 'jira_login',
          kind: 'basic',
          hosts: ['jira.example.com'],
        },
      },
    };

    const widget: InlineWidgetPayload = {
      widget_id: 'w_inbox_secret',
      kind: 'inbox_stack',
      can_edit: true,
      data: { items: [tokenSecretQuestion, basicSecretQuestion] },
    };

    render(wrap(<InboxStackWidget widget={widget} />));

    // Must never render free-text /agents/question reply box.
    expect(screen.queryByLabelText('Reply to question')).toBeNull();
    expect(screen.getAllByText('Saved directly to your vault — never sent to the model')).toHaveLength(2);

    const tokenInput = screen.getByLabelText('github_token');
    expect(tokenInput).toHaveAttribute('type', 'password');
    expect(tokenInput).toHaveAttribute('autocomplete', 'new-password');

    await user.type(tokenInput, 'ghp_topsecret_token');
    await user.click(screen.getAllByRole('button', { name: 'Save to vault' })[0]);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/credentials/requests/q-secret-tok', {
        value: 'ghp_topsecret_token',
      });
    });
    expect(postSpy).not.toHaveBeenCalledWith('/agents/question', expect.objectContaining({ action: 'answer' }));

    // Basic credentials form: username + masked password.
    const userInput = screen.getByLabelText('Username');
    const passInput = screen.getByLabelText('Password');
    expect(passInput).toHaveAttribute('type', 'password');
    expect(passInput).toHaveAttribute('autocomplete', 'new-password');

    // Simulate 409 error first -> wipes secret inputs and stays unsettled with inline error.
    postSpy.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail: 'Open this chat on Desktop to save the sign-in.' } },
    });

    await user.type(userInput, 'alice');
    await user.type(passInput, 's3cr3t!');
    await user.click(screen.getByRole('button', { name: 'Save to vault' }));

    expect(await screen.findByText('Open this chat on Desktop to save the sign-in.')).toBeInTheDocument();
    expect(passInput).toHaveValue('');
    expect(userInput).toHaveValue('');
    expect(screen.queryByText('Resolved on another device')).toBeNull();

    // Decline posts cancel to /agents/question without leaking any secret.
    await user.click(screen.getByRole('button', { name: 'Decline' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/agents/question', {
        request_id: 'q-secret-basic',
        action: 'cancel',
      });
    });
  });

  it('keeps chat question unsettled with inline error on HTTP 409', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'post').mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail: 'Open this chat on Laptop to answer.' } },
    });

    const questionItem: InboxQuestion = {
      kind: 'question',
      id: 'q-chat-409',
      session_id: 's1',
      stream_id: 'st1',
      agent_name: 'Assistant',
      created_at: null,
      question: {
        request_id: 'q-chat-409',
        prompt: 'Which branch?',
        allow_free_text: true,
      },
    };

    render(
      wrap(
        <InboxStackWidget
          widget={{ widget_id: 'w_q_409', kind: 'inbox_stack', can_edit: true, data: { items: [questionItem] } }}
        />,
      ),
    );

    await user.type(screen.getByLabelText('Reply to question'), 'main');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    expect(await screen.findByText('Open this chat on Laptop to answer.')).toBeInTheDocument();
    expect(screen.queryByText('Resolved on another device')).toBeNull();
  });

  it('renders non-app_control approvals neutrally without Tier 2 branding and forwards answer_on_device', () => {
    vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);

    const standardApproval = makeApproval({
      id: 'apr-bash',
      tool_name: 'bash',
      categories: ['shell'],
      details: 'Run tests',
      params: { command: 'npm test' },
    });

    const deviceLockedAppControl = makeApproval({
      id: 'apr-device',
      tool_name: 'manage_settings',
      categories: ['app_control'],
      details: 'Change theme',
      answer_on_device: 'Office MacBook',
    } as Partial<InboxApproval> & { categories?: string[]; answer_on_device?: string });

    render(
      wrap(
        <InboxStackWidget
          widget={{
            widget_id: 'w_mixed',
            kind: 'inbox_stack',
            can_edit: true,
            data: { items: [standardApproval, deviceLockedAppControl] },
          }}
        />,
      ),
    );

    // Non-app_control approval gets neutral Allow / Deny without Tier 2 banner.
    expect(screen.getByText('Run tests')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Allow' })).toBeInTheDocument();
    // Only the single app_control approval should carry the Tier 2 banner.
    expect(screen.getAllByText('TIER 2 · PERSON-ONLY APPROVAL')).toHaveLength(1);
    expect(screen.getAllByText('Auto-reviewer disabled')).toHaveLength(1);
    // answer_on_device is forwarded and shown on the device-locked card.
    expect(screen.getByText('Open this chat on Office MacBook to approve.')).toBeInTheDocument();
  });

  it('fetches /inbox directly and resolves out of Loading state under React.StrictMode', async () => {
    const getSpy = vi.spyOn(api, 'get').mockResolvedValue({
      data: {
        items: [
          makeApproval({
            id: 'apr-strict-1',
            tool_name: 'bash',
            categories: ['shell'],
            details: 'Loaded under StrictMode',
          }),
        ],
      },
    } as never);
    vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);

    render(
      <React.StrictMode>
        {wrap(
          <InboxStackWidget
            widget={{ widget_id: 'w_strict', kind: 'inbox_stack', can_edit: true, data: {} }}
          />,
        )}
      </React.StrictMode>,
    );

    expect(await screen.findByText('Loaded under StrictMode')).toBeInTheDocument();
    expect(screen.queryByText('Loading inbox…')).toBeNull();
    expect(getSpy).toHaveBeenCalledWith(
      '/inbox',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it('collects all answers across multi-question and multi-select inbox requests before posting answers[]', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);

    const multiQuestionItem: InboxQuestion = {
      kind: 'question',
      id: 'q-multi-1',
      session_id: 's1',
      stream_id: 'st1',
      agent_name: 'Assistant',
      created_at: null,
      question: {
        request_id: 'q-multi-1',
        prompt: 'Which environment?',
        options: [
          { id: 'staging', label: 'Staging' },
          { id: 'prod', label: 'Production' },
        ],
        allow_free_text: false,
        questions: [
          {
            id: 'env',
            prompt: 'Which environment?',
            options: [
              { id: 'staging', label: 'Staging' },
              { id: 'prod', label: 'Production' },
            ],
            multiple: false,
            allow_free_text: false,
          },
          {
            id: 'checks',
            prompt: 'Which checks should run?',
            options: [
              { id: 'lint', label: 'Lint' },
              { id: 'unit', label: 'Unit tests' },
              { id: 'e2e', label: 'E2E' },
            ],
            multiple: true,
            allow_free_text: true,
          },
          {
            id: 'notes',
            prompt: 'Any release notes?',
            options: [],
            multiple: false,
            allow_free_text: true,
          },
        ],
      },
    };

    render(
      wrap(
        <InboxStackWidget
          widget={{ widget_id: 'w_multi_q', kind: 'inbox_stack', can_edit: true, data: { items: [multiQuestionItem] } }}
        />,
      ),
    );

    // Step 1 of 3: clicking a single-select option must NOT immediately resolve the request.
    expect(screen.getByText('Question 1 of 3 · Assistant')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
    await user.click(screen.getByRole('radio', { name: 'Staging' }));
    expect(postSpy).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText('Question 2 of 3 · Assistant')).toBeInTheDocument();

    // Step 2 of 3 (multi-select): select two options without prematurely submitting.
    const lintBox = screen.getByRole('checkbox', { name: 'Lint' });
    const unitBox = screen.getByRole('checkbox', { name: 'Unit tests' });
    await user.click(lintBox);
    await user.click(unitBox);
    expect(lintBox).toHaveAttribute('aria-checked', 'true');
    expect(unitBox).toHaveAttribute('aria-checked', 'true');
    expect(postSpy).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText('Question 3 of 3 · Assistant')).toBeInTheDocument();

    // Step 3 of 3: Skip marks only the 3rd question skipped and posts the full answers array.
    await user.click(screen.getByRole('button', { name: 'Skip' }));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/agents/question', {
        request_id: 'q-multi-1',
        action: 'answer',
        answers: [
          { question_id: 'env', option_ids: ['staging'] },
          { question_id: 'checks', option_ids: ['lint', 'unit'] },
          { question_id: 'notes', skipped: true },
        ],
      });
    });
    expect(await screen.findByText('✓ All caught up · 1 answered')).toBeInTheDocument();
  });

  it('supports single multi-select inbox questions without resolving on the first click', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValue({ data: { ok: true } } as never);

    const multiSelectItem: InboxQuestion = {
      kind: 'question',
      id: 'q-ms-1',
      session_id: 's1',
      stream_id: 'st1',
      agent_name: 'Assistant',
      created_at: null,
      question: {
        request_id: 'q-ms-1',
        prompt: 'Select target platforms',
        multiple: true,
        allow_free_text: false,
        options: [
          { id: 'web', label: 'Web' },
          { id: 'desktop', label: 'Desktop' },
          { id: 'mobile', label: 'Mobile' },
        ],
      },
    };

    render(
      wrap(
        <InboxStackWidget
          widget={{ widget_id: 'w_ms_q', kind: 'inbox_stack', can_edit: true, data: { items: [multiSelectItem] } }}
        />,
      ),
    );

    const sendBtn = screen.getByRole('button', { name: 'Send answer' });
    expect(sendBtn).toBeDisabled();

    await user.click(screen.getByRole('checkbox', { name: 'Web' }));
    await user.click(screen.getByRole('checkbox', { name: 'Mobile' }));
    expect(postSpy).not.toHaveBeenCalled();
    expect(sendBtn).toBeEnabled();

    await user.click(sendBtn);
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/agents/question', {
        request_id: 'q-ms-1',
        action: 'answer',
        answers: [{ question_id: 'q1', option_ids: ['web', 'mobile'] }],
      });
    });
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
    expect(getSpy).toHaveBeenCalledWith(
      '/swarms/sw-42',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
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
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel?run_id=run-77');
    });
    expect(screen.getByText('cancelled')).toBeInTheDocument();
    expect(stopBtn).toBeDisabled();
  });

  it('posts /tasks/{id}/cancel without run_id when task_run omits run_id', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({ data: { status: 'cancelled' } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_live_task_no_run_id',
      kind: 'live_run_strip',
      title: 'Unbound task',
      can_edit: true,
      data: {
        entity_kind: 'task_run',
        task_id: 'task-9',
        status: 'running',
      },
    };

    render(wrap(<LiveRunStripWidget widget={widget} />));
    await user.click(screen.getByRole('button', { name: 'Stop' }));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel');
    });
    expect(screen.getByText('cancelled', { selector: 'span' })).toBeInTheDocument();
  });

  it('appends run_id to custom task_run cancel stop_endpoint without duplicating existing run_id', async () => {
    const user = userEvent.setup();
    const postSpy = vi
      .spyOn(api, 'post')
      .mockResolvedValue({ data: { status: 'cancelled' } } as never);

    const { rerender } = render(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_task_custom_stop',
            kind: 'live_run_strip',
            title: 'Custom cancel endpoint',
            can_edit: true,
            data: {
              entity_kind: 'task_run',
              task_id: 'task-9',
              run_id: 'run-77',
              stop_endpoint: '/api/v1/tasks/task-9/cancel',
              status: 'running',
            },
          }}
        />,
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel?run_id=run-77');
    });

    rerender(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_task_custom_stop_query',
            kind: 'live_run_strip',
            title: 'Custom cancel endpoint with query',
            can_edit: true,
            data: {
              entity_kind: 'task_run',
              task_id: 'task-9',
              run_id: 'run-77',
              stop_endpoint: '/api/v1/tasks/task-9/cancel?reason=stale#top',
              status: 'running',
            },
          }}
        />,
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel?reason=stale&run_id=run-77#top');
    });

    rerender(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_task_custom_stop_existing_run_id',
            kind: 'live_run_strip',
            title: 'Custom cancel endpoint with existing run_id',
            can_edit: true,
            data: {
              entity_kind: 'task_run',
              task_id: 'task-9',
              run_id: 'run-77',
              stop_endpoint: '/api/v1/tasks/task-9/cancel?run_id=run-88',
              status: 'running',
            },
          }}
        />,
      ),
    );

    await user.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel?run_id=run-88');
    });
  });

  it('displays conflict error alert on HTTP 409 from Stop without marking the card stopped', async () => {
    const user = userEvent.setup();
    const postSpy = vi.spyOn(api, 'post').mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail: 'That task run is no longer active.' } },
    });

    const widget: InlineWidgetPayload = {
      widget_id: 'w_live_task_409',
      kind: 'live_run_strip',
      title: 'Historical task run',
      can_edit: true,
      data: {
        entity_kind: 'task_run',
        task_id: 'task-9',
        run_id: 'run-77',
        status: 'running',
      },
    };

    render(wrap(<LiveRunStripWidget widget={widget} />));
    const stopBtn = screen.getByRole('button', { name: 'Stop' });
    await user.click(stopBtn);

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/tasks/task-9/cancel?run_id=run-77');
    });
    expect(await screen.findByRole('alert')).toHaveTextContent('That task run is no longer active.');
    expect(screen.getByText('running', { selector: 'span' })).toBeInTheDocument();
    expect(screen.queryByText('stopped')).toBeNull();
    expect(screen.queryByText('cancelled')).toBeNull();
    expect(stopBtn).toBeEnabled();
  });

  it('prevents an in-flight poll started before Stop from resurrecting a stopped run', async () => {
    vi.useFakeTimers();
    let resolveStalePoll!: (val: unknown) => void;
    const stalePollPromise = new Promise((resolve) => {
      resolveStalePoll = resolve;
    });
    const getSpy = vi.spyOn(api, 'get').mockReturnValueOnce(stalePollPromise as never);
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({ data: { status: 'stopped' } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_live_race',
      kind: 'live_run_strip',
      title: 'Race swarm',
      can_edit: true,
      data: {
        entity_kind: 'swarm',
        swarm_id: 'sw-race',
        status: 'running',
        ledger: { total: 4, done: 1, failed: 0, stopped: 0 },
      },
    };

    render(wrap(<LiveRunStripWidget widget={widget} />));

    // Trigger poll tick so a request is in flight.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);

    // Click Stop while poll is still in flight.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
      await Promise.resolve();
    });
    expect(postSpy).toHaveBeenCalledWith('/swarms/sw-race/stop');
    expect(screen.getByText('stopped')).toBeInTheDocument();

    // Now the stale poll resolves late with "running" — it MUST be ignored.
    await act(async () => {
      resolveStalePoll({
        data: { status: 'running', ledger: { total: 4, done: 2, failed: 0, stopped: 0 } },
      });
      await stalePollPromise;
    });
    expect(screen.getByText('stopped')).toBeInTheDocument();
    expect(screen.queryByText('running')).toBeNull();
    vi.useRealTimers();
  });

  it('stops polling and shows an inline error on HTTP 404 or 403', async () => {
    vi.useFakeTimers();
    const getSpy = vi.spyOn(api, 'get').mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 404, data: { detail: 'Swarm not found' } },
    });

    const { rerender } = render(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_404',
            kind: 'live_run_strip',
            title: 'Vanished swarm',
            data: { entity_kind: 'swarm', swarm_id: 'sw-404', status: 'running' },
          }}
        />,
      ),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('alert')).toHaveTextContent('Swarm not found');

    // Subsequent ticks must not poll again.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(7500);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);

    // Also verify 403 stops polling.
    getSpy.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 403, data: { detail: 'Forbidden' } },
    });
    rerender(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_403',
            kind: 'live_run_strip',
            title: 'Forbidden swarm',
            data: { entity_kind: 'swarm', swarm_id: 'sw-403', status: 'running' },
          }}
        />,
      ),
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2500);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('alert')).toHaveTextContent('Forbidden');
    await act(async () => {
      await vi.advanceTimersByTimeAsync(7500);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });

  it('clamps ledger progress percent to [0, 100] and guards NaN/Infinity', () => {
    const { rerender } = render(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_clamp_hi',
            kind: 'live_run_strip',
            title: 'Overflow ledger',
            data: {
              entity_kind: 'swarm',
              swarm_id: 'sw-hi',
              status: 'completed',
              ledger: { total: 2, done: 5, failed: 1, stopped: 0 },
            },
          }}
        />,
      ),
    );
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100');

    rerender(
      wrap(
        <LiveRunStripWidget
          widget={{
            widget_id: 'w_live_clamp_nan',
            kind: 'live_run_strip',
            title: 'NaN ledger',
            data: {
              entity_kind: 'swarm',
              swarm_id: 'sw-nan',
              status: 'running',
              ledger: { total: Number.NaN, done: Number.POSITIVE_INFINITY, failed: -3, stopped: 0 },
            },
          }}
        />,
      ),
    );
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0');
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
