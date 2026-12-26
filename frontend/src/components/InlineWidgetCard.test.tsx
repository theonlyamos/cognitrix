import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { InlineWidgetCard, WidgetGroup, resolveSafeApiEndpoint } from '@/components/InlineWidgetCard';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import type { ChatMessage } from '@/context/SessionContext';
import { api } from '@/lib/api';
import { parseInlineWidget, parseWidgetsFromOutcome, type InlineWidgetPayload } from '@/lib/uiActions';

function wrap(ui: JSX.Element) {
  return <MemoryRouter>{ui}</MemoryRouter>;
}

describe('parseInlineWidget & resolveSafeApiEndpoint', () => {
  it('preserves widget_id (with id fallback), data, stage_link, can_edit, subtitle, tier, and undo_id', () => {
    const parsed = parseInlineWidget({
      id: 'w_provider_123',
      kind: 'auth_secret_card',
      title: 'Add model provider API key (openai)',
      subtitle: 'Submitted directly from your browser to Cognitrix.',
      tier: 3,
      can_edit: false,
      undo_id: null,
      stage_link: {
        label: 'Models & Keys',
        route: '/settings/models',
        stage: { kind: 'settings', section: 'models' },
      },
      data: {
        handoff_kind: 'provider_key_entry',
        direct_only: true,
        endpoint: '/api/v1/providers/keys/openai',
        method: 'PUT',
        fields: [{ name: 'api_key', label: 'API key', type: 'password', required: true }],
      },
    });

    expect(parsed).toEqual({
      widget_id: 'w_provider_123',
      kind: 'auth_secret_card',
      title: 'Add model provider API key (openai)',
      subtitle: 'Submitted directly from your browser to Cognitrix.',
      tier: 3,
      can_edit: false,
      undo_id: null,
      stage_link: {
        label: 'Models & Keys',
        route: '/settings/models',
        stage: { kind: 'settings', section: 'models' },
      },
      data: {
        handoff_kind: 'provider_key_entry',
        direct_only: true,
        endpoint: '/api/v1/providers/keys/openai',
        method: 'PUT',
        fields: [{ name: 'api_key', label: 'API key', type: 'password', required: true }],
      },
    });

    const fromOutcome = parseWidgetsFromOutcome({
      widgets: [
        { widget_id: 'w_1', kind: 'auth_secret_card', data: { endpoint: '/api/v1/credentials' } },
        { id: 'w_1', kind: 'auth_secret_card', data: { endpoint: '/api/v1/duplicate' } },
      ],
    });
    expect(fromOutcome).toHaveLength(1);
    expect(fromOutcome[0].data).toEqual({ endpoint: '/api/v1/credentials' });
  });

  it('strictly validates /api/v1/ endpoints and strips /api/v1 prefix for axios', () => {
    expect(resolveSafeApiEndpoint('/api/v1/tailscale/connect')).toBe('/tailscale/connect');
    expect(resolveSafeApiEndpoint('/api/v1/providers/keys/openai')).toBe('/providers/keys/openai');
    expect(resolveSafeApiEndpoint('/api/v1/mcp/apps/github/connect')).toBe('/mcp/apps/github/connect');

    expect(resolveSafeApiEndpoint('/api/v1/mcp/apps/{id}/connect')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/mcp/apps/../admin')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/mcp/apps/%2e%2e/admin')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1//evil')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/foo\\bar')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/foo\nbar')).toBeNull();
    expect(resolveSafeApiEndpoint('https://evil.example/api/v1/foo')).toBeNull();
    expect(resolveSafeApiEndpoint('/settings/app')).toBeNull();
    expect(resolveSafeApiEndpoint('/api/v1/')).toBeNull();
  });
});

describe('InlineWidgetCard', () => {
  const createRequestSpy = () => vi.spyOn(api, 'request');
  let requestSpy: ReturnType<typeof createRequestSpy>;

  beforeEach(() => {
    requestSpy = createRequestSpy();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders Tier 3 auth_secret_card with card_kind/direct_to_server, submits directly, and clears secrets immediately', async () => {
    const user = userEvent.setup();
    requestSpy.mockResolvedValueOnce({ data: { ok: true } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'wgt_cred_1',
      kind: 'auth_secret_card',
      title: 'Save sign-in to credential vault',
      subtitle: 'Stored encrypted; agents reference it only by placeholder.',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'Saved sign-ins', route: '/settings/apps' },
      data: {
        card_kind: 'credential_vault',
        direct_to_server: true,
        endpoint: '/api/v1/credentials',
        method: 'POST',
        note: 'Only hosts listed below receive this token.',
        fields: [
          { name: 'name', label: 'Credential name', type: 'text', required: true },
          { name: 'allowed_hosts', label: 'Allowed hosts', type: 'hosts', required: true },
          { name: 'value', label: 'Token / password', type: 'password', required: true },
        ],
      },
    };

    const { container } = render(wrap(<InlineWidgetCard widget={widget} />));

    expect(container.querySelector('[data-widget-id="wgt_cred_1"]')).not.toBeNull();
    expect(screen.getByText('Direct to Cognitrix — never shared with agents')).toBeInTheDocument();
    expect(screen.getByText('Only hosts listed below receive this token.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Saved sign-ins' })).toHaveAttribute('href', '/settings/apps');

    const nameInput = screen.getByLabelText(/Credential name/i);
    const hostsInput = screen.getByLabelText(/Allowed hosts/i);
    const secretInput = screen.getByLabelText(/Token \/ password/i);
    expect(secretInput).toHaveAttribute('type', 'password');

    await user.type(nameInput, 'github_pat');
    await user.type(hostsInput, 'api.github.com, uploads.github.com');
    await user.type(secretInput, 'ghp_supersecret123');
    await user.click(screen.getByRole('button', { name: 'Save directly' }));

    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/credentials',
        method: 'POST',
        data: {
          name: 'github_pat',
          allowed_hosts: ['api.github.com', 'uploads.github.com'],
          value: 'ghp_supersecret123',
        },
      });
    });

    // Secret inputs are cleared immediately on success.
    expect(secretInput).toHaveValue('');
    expect(nameInput).toHaveValue('');
    expect(screen.getByText('Saved directly to Cognitrix.')).toBeInTheDocument();
  });

  it('supports handoff_kind/direct_only and wraps PUT /api/v1/settings/app body in { values }', async () => {
    const user = userEvent.setup();
    requestSpy.mockResolvedValueOnce({ data: { ok: true } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'w_settings_1',
      kind: 'auth_secret_card',
      title: 'Auto-approve safety switch',
      subtitle: 'Submitted directly from your browser to Cognitrix.',
      tier: 3,
      can_edit: true,
      stage_link: {
        label: 'Advanced',
        route: '/settings/advanced',
        stage: { kind: 'settings', section: 'advanced' },
      },
      data: {
        handoff_kind: 'auto_approve',
        direct_only: true,
        endpoint: '/api/v1/settings/app',
        method: 'PUT',
        fields: [
          { name: 'COGNITRIX_AUTO_APPROVE', label: 'Enable auto-approve', type: 'toggle', required: true },
        ],
      },
    };

    const onOpenStage = vi.fn();
    render(wrap(<InlineWidgetCard widget={widget} onOpenStage={onOpenStage} />));

    await user.click(screen.getByLabelText('Enable auto-approve'));
    await user.click(screen.getByRole('button', { name: 'Save directly' }));

    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/settings/app',
        method: 'PUT',
        data: { values: { COGNITRIX_AUTO_APPROVE: true } },
      });
    });

    await user.click(screen.getByRole('button', { name: 'Advanced' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'settings', section: 'advanced' },
      widget.stage_link,
    );
  });

  it('parses secret_map fields and submits directly on PATCH', async () => {
    const user = userEvent.setup();
    requestSpy.mockResolvedValueOnce({ data: { ok: true } } as never);

    const widget: InlineWidgetPayload = {
      widget_id: 'wgt_mcp_1',
      kind: 'auth_secret_card',
      title: 'Save MCP server secret headers',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'MCP servers', route: '/settings/apps' },
      data: {
        card_kind: 'mcp_secret_headers',
        direct_to_server: true,
        endpoint: '/api/v1/mcp/servers/srv-1',
        method: 'PATCH',
        fields: [
          { name: 'headers', label: 'Secret headers', type: 'secret_map', required: false },
          { name: 'env', label: 'Secret env', type: 'secret_map', required: false },
        ],
      },
    };

    render(wrap(<InlineWidgetCard widget={widget} />));
    const headersArea = screen.getByLabelText('Secret headers');
    await user.type(headersArea, 'Authorization=Bearer secret-tok');
    await user.click(screen.getByRole('button', { name: 'Save directly' }));

    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/mcp/servers/srv-1',
        method: 'PATCH',
        data: { headers: { Authorization: 'Bearer secret-tok' } },
      });
    });
    expect(headersArea).toHaveValue('');
  });

  it('shows admin-required notice + stage_link without form when can_edit is false', () => {
    const widget: InlineWidgetPayload = {
      widget_id: 'wgt_admin_only',
      kind: 'auth_secret_card',
      title: 'Authenticate Tailscale',
      tier: 3,
      can_edit: false,
      stage_link: { label: 'Tailscale', route: '/settings/network' },
      data: {
        card_kind: 'tailscale_auth',
        endpoint: '/api/v1/tailscale/connect',
        method: 'POST',
        direct_to_server: true,
        fields: [{ name: 'auth_key', label: 'Tailscale auth key', type: 'password' }],
      },
    };

    render(wrap(<InlineWidgetCard widget={widget} />));
    expect(screen.getByText('Admin access is required to change this setting.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save directly' })).toBeNull();
    expect(screen.queryByLabelText('Tailscale auth key')).toBeNull();
    expect(screen.getByRole('link', { name: 'Tailscale' })).toHaveAttribute('href', '/settings/network');
  });

  it('renders direct POST action for empty-fields concrete endpoints and shows pair code / opens auth URL', async () => {
    const user = userEvent.setup();
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);

    requestSpy.mockResolvedValueOnce({ data: { code: 'PAIR-7492' } } as never);
    const pairWidget: InlineWidgetPayload = {
      widget_id: 'wgt_pair',
      kind: 'auth_secret_card',
      title: 'Pair a new device',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'Devices', route: '/settings/account#devices' },
      data: {
        card_kind: 'pair_new_device',
        endpoint: '/api/v1/devices/pair-code',
        method: 'POST',
        direct_to_server: true,
        fields: [],
      },
    };

    render(wrap(<InlineWidgetCard widget={pairWidget} />));
    await user.click(screen.getByRole('button', { name: 'Generate pairing code' }));

    await waitFor(() => {
      expect(requestSpy).toHaveBeenCalledWith({
        url: '/devices/pair-code',
        method: 'POST',
        data: {},
      });
    });
    expect(screen.getByText('PAIR-7492')).toBeInTheDocument();

    requestSpy.mockResolvedValueOnce({ data: { authorize_url: 'https://accounts.example/oauth' } } as never);
    const oauthWidget: InlineWidgetPayload = {
      widget_id: 'wgt_oauth',
      kind: 'auth_secret_card',
      title: 'Connect app with OAuth',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'Connected apps', route: '/settings/apps' },
      data: {
        card_kind: 'oauth_connect',
        endpoint: '/api/v1/mcp/apps/github/connect',
        method: 'POST',
        direct_to_server: true,
        fields: [],
      },
    };

    render(wrap(<InlineWidgetCard widget={oauthWidget} />));
    await user.click(screen.getByRole('button', { name: 'Start sign-in' }));

    await waitFor(() => {
      expect(openSpy).toHaveBeenCalledWith(
        'https://accounts.example/oauth',
        '_blank',
        'noopener,noreferrer',
      );
    });
    expect(screen.getByRole('link', { name: 'Open sign-in page' })).toHaveAttribute(
      'href',
      'https://accounts.example/oauth',
    );
  });

  it('preserves the ChatGPT sign-in flow_id and pasted-callback fallback for remote browsers', async () => {
    const user = userEvent.setup();
    const fakeTab = { location: { href: '' }, close: vi.fn() };
    vi.spyOn(window, 'open').mockReturnValue(fakeTab as unknown as Window);
    const postSpy = vi.spyOn(api, 'post').mockImplementation(async (url) => {
      if (url === '/providers/chatgpt/plan/sign-in') {
        return {
          data: {
            flow_id: 'flow-remote-42',
            authorize_url: 'https://auth.openai.com/authorize?state=xyz',
            redirect_uri: 'http://127.0.0.1:1455/auth/callback',
          },
        } as never;
      }
      if (url === '/providers/chatgpt/plan/flows/flow-remote-42/address') {
        return { data: { status: 'done', error: null } } as never;
      }
      throw new Error(`Unexpected POST ${url}`);
    });
    vi.spyOn(api, 'get').mockResolvedValue({ data: { status: 'pending', error: null } } as never);

    const chatGPTWidget: InlineWidgetPayload = {
      widget_id: 'wgt_chatgpt',
      kind: 'auth_secret_card',
      title: 'Sign in with ChatGPT plan',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'Models & Keys', route: '/settings/models' },
      data: {
        card_kind: 'chatgpt_plan_signin',
        endpoint: '/api/v1/providers/chatgpt/plan/sign-in',
        method: 'POST',
        direct_to_server: true,
        fields: [
          {
            name: 'new_account',
            label: 'Sign in with a different ChatGPT account',
            type: 'toggle',
            required: false,
          },
        ],
      },
    };

    render(wrap(<InlineWidgetCard widget={chatGPTWidget} />));
    await user.click(screen.getByLabelText('Sign in with a different ChatGPT account'));
    await user.click(screen.getByRole('button', { name: 'Start sign-in' }));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/providers/chatgpt/plan/sign-in', { new_account: true });
    });
    expect(fakeTab.location.href).toBe('https://auth.openai.com/authorize?state=xyz');
    expect(screen.getByRole('link', { name: 'Open sign-in page' })).toHaveAttribute(
      'href',
      'https://auth.openai.com/authorize?state=xyz',
    );

    const addressInput = await screen.findByPlaceholderText('http://127.0.0.1:1455/auth/callback?code=…');
    await user.type(addressInput, 'http://127.0.0.1:1455/auth/callback?code=abc123&state=xyz');
    await user.click(screen.getByRole('button', { name: 'Use address' }));

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith('/providers/chatgpt/plan/flows/flow-remote-42/address', {
        url: 'http://127.0.0.1:1455/auth/callback?code=abc123&state=xyz',
      });
    });
    expect(await screen.findByText('Saved directly to Cognitrix.')).toBeInTheDocument();
  });

  it('refuses direct action for placeholder or traversal endpoints and keeps stage_link fallback', () => {
    const widget: InlineWidgetPayload = {
      widget_id: 'wgt_placeholder',
      kind: 'auth_secret_card',
      title: 'Connect app with OAuth',
      tier: 3,
      can_edit: true,
      stage_link: { label: 'Connected apps', route: '/settings/apps' },
      data: {
        card_kind: 'oauth_connect',
        endpoint: '/api/v1/mcp/apps/{id}/connect',
        method: 'POST',
        direct_to_server: true,
        fields: [],
      },
    };

    render(wrap(<InlineWidgetCard widget={widget} />));
    expect(screen.queryByRole('button', { name: 'Start sign-in' })).toBeNull();
    expect(screen.getByRole('link', { name: 'Connected apps' })).toHaveAttribute('href', '/settings/apps');
  });

  it('renders settings_card and integrates WidgetGroup + onOpenStage in ChatMessageRow', async () => {
    const user = userEvent.setup();
    const onOpenStage = vi.fn();

    const msg: ChatMessage = {
      id: 'm-tool-1',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'tc-1',
          name: 'manage_settings',
          status: 'done',
          result: 'Opened inline settings card.',
          notices: [
            {
              undo_id: 'u-1',
              category: 'setting',
              label: 'Quiet hours updated',
              stage_link: {
                label: 'Assistant',
                route: '/settings/assistant',
                stage: { kind: 'settings', section: 'assistant' },
              },
            },
          ],
          widgets: [
            {
              widget_id: 'w_settings_card',
              kind: 'settings_card',
              title: 'Settings: Assistant',
              subtitle: 'Adjust these settings inline.',
              stage_link: {
                label: 'Open Assistant settings',
                route: '/settings/assistant',
                stage: { kind: 'settings', section: 'assistant' },
              },
            },
          ],
        },
      ],
    };

    const { container } = render(
      wrap(
        <ChatMessageRow
          message={msg}
          isLast={false}
          streaming={false}
          onOpenStage={onOpenStage}
        />,
      ),
    );

    expect(container.querySelector('[data-widget-id="w_settings_card"]')).not.toBeNull();
    expect(screen.getByText('Settings: Assistant')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Open Assistant settings' }));
    expect(onOpenStage).toHaveBeenCalledWith(
      { kind: 'settings', section: 'assistant' },
      expect.objectContaining({ label: 'Open Assistant settings', route: '/settings/assistant' }),
    );

    await user.click(screen.getByRole('button', { name: 'Assistant' }));
    expect(onOpenStage).toHaveBeenCalledTimes(2);
  });

  it('WidgetGroup returns null for empty list', () => {
    const { container } = render(wrap(<WidgetGroup widgets={[]} />));
    expect(container.firstChild).toBeNull();
  });
});
