import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AgentDetail from '@/pages/AgentDetail';
import AgentPage from '@/pages/AgentPage';
import { clearModelCache } from '@/lib/liveModels';

const harness = vi.hoisted(() => ({
  resources: new Map<string, { data?: unknown; loading?: boolean; error?: string | null }>(),
  refetch: vi.fn(),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
}));

vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => {
    const state = path ? harness.resources.get(path) : undefined;
    return {
      data: state?.data,
      loading: state?.loading ?? false,
      error: state?.error ?? null,
      refetch: harness.refetch,
      setData: vi.fn(),
    };
  },
}));

// Keep the real errorMessage implementation so FastAPI error payloads hit the
// exact code path the browser runs.
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    api: {
      get: harness.apiGet,
      post: harness.apiPost,
      put: harness.apiPut,
      patch: harness.apiPatch,
      delete: harness.apiDelete,
    },
  };
});

/** Exact FastAPI 422 payload produced when POST /agents validates Agent.llm for vertex without a key file. */
const VERTEX_422_ERROR = {
  isAxiosError: true,
  response: {
    status: 422,
    data: {
      detail: [
        {
          type: 'value_error',
          loc: ['body', 'llm'],
          msg: "Value error, Missing service-account key file for provider 'vertex'. Add it in Settings, Models and keys.",
          input: { provider: 'vertex', model: 'google/gemini-4-hydrogen' },
          ctx: { error: {} },
        },
      ],
    },
  },
};

function renderAgentDetail(path = '/agents/agent-1/general') {
  return render(
    <MemoryRouter initialEntries={[path]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Routes>
        <Route path="/agents/:agentId" element={<AgentDetail />} />
        <Route path="/agents/:agentId/:tab" element={<AgentDetail />} />
        <Route path="/agents" element={<div>Agent list</div>} />
        <Route path="/home" element={<div>Chat home</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

function renderAgentNew() {
  return render(
    <MemoryRouter initialEntries={['/agents/new']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <Routes>
        <Route path="/agents/new" element={<AgentPage />} />
        <Route path="/agents/:agentId" element={<div>Agent details destination</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('Google Vertex AI agent provider flows', () => {
  beforeEach(() => {
    clearModelCache();
    harness.resources.clear();
    harness.resources.set('/agents/agent-1', {
      data: {
        id: 'agent-1',
        name: 'Agent One',
        system_prompt: 'Be precise.',
        llm: { provider: 'openai', model: 'gpt-6.2-sol', temperature: 0.2, max_tokens: 4096 },
        tools: [],
      },
    });
    harness.resources.set('/agents/agent-1/overview', {
      data: {
        stats: { chats_week: 0, running_chats: 0, task_runs_week: 0, failed_runs_week: 0, pending_approvals: 0 },
        recent_chats: [],
        tasks: [],
        approvals: [],
        teams: [],
      },
    });
    harness.resources.set('/agents/agent-1/bench', {
      data: { cases: [], runs: [], max_cases: 10, pass_score: 7 },
    });
    harness.resources.set('/agents/options', {
      data: { reviewer: { mode: 'off', provider: '', model: '', max_allow: 'medium' }, coding_clis: [], default_max_runs_per_day: 24 },
    });
    harness.resources.set('/tools', { data: [] });
    harness.resources.set('/agents', { data: [] });
    harness.refetch.mockReset();
    harness.apiGet.mockReset().mockImplementation(async (url: string) => {
      if (url.startsWith('/providers/vertex/models')) {
        return { data: { models: [], live: false, reason: "Couldn't list Google Vertex AI models" } };
      }
      if (url === '/memories') return { data: { memories: [] } };
      return { data: { models: [], live: false } };
    });
    harness.apiPost.mockReset().mockResolvedValue({ data: {} });
    harness.apiPut.mockReset().mockResolvedValue({ data: {} });
    harness.apiPatch.mockReset().mockResolvedValue({ data: {} });
    harness.apiDelete.mockReset().mockResolvedValue({ data: {} });
    localStorage.clear();
  });

  it('does not blank-screen AgentDetail when selecting vertex and saving hits a FastAPI 422 validation error', async () => {
    harness.apiPost.mockRejectedValueOnce(VERTEX_422_ERROR);
    renderAgentDetail('/agents/agent-1/general');

    const providerSelect = screen.getByLabelText('Provider');
    await userEvent.selectOptions(providerSelect, 'vertex');

    expect(providerSelect).toHaveValue('vertex');
    expect(screen.getByLabelText('Model')).toHaveValue('google/gemini-4-hydrogen');

    await userEvent.click(screen.getByRole('button', { name: 'Save changes' }));

    expect(await screen.findByRole('status')).toHaveTextContent(
      "Missing service-account key file for provider 'vertex'. Add it in Settings, Models and keys.",
    );
    // Page must remain mounted (not blank-screened by an uncaught React render error).
    expect(screen.getByRole('heading', { name: 'Agent One' })).toBeInTheDocument();
  });

  it('does not blank-screen AgentPage when creating an agent with vertex hits a FastAPI 422 validation error', async () => {
    harness.apiPost.mockRejectedValueOnce(VERTEX_422_ERROR);
    renderAgentNew();

    await userEvent.type(screen.getByPlaceholderText('Research Assistant'), 'Vertex Helper');
    await userEvent.type(screen.getByLabelText('What is it for?'), 'Runs Gemini via Vertex AI.');
    await userEvent.click(screen.getByRole('button', { name: 'Change model' }));

    const providerSelect = screen.getByLabelText(/Provider/i);
    await userEvent.selectOptions(providerSelect, 'vertex');
    expect(providerSelect).toHaveValue('vertex');

    const modelSelect = screen.getByLabelText(/Model/i);
    expect(modelSelect).toHaveValue('google/gemini-4-hydrogen');

    await userEvent.click(screen.getByRole('button', { name: /Create agent/ }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      "Missing service-account key file for provider 'vertex'. Add it in Settings, Models and keys.",
    );
    expect(screen.getByRole('heading', { name: 'New agent' })).toBeInTheDocument();
  });

  it('renders cleanly across AgentDetail tabs when an agent uses vertex', async () => {
    harness.resources.set('/agents/agent-1', {
      data: {
        id: 'agent-1',
        name: 'Vertex Agent',
        system_prompt: 'Be precise.',
        llm: {
          provider: 'vertex',
          model: 'google/gemini-4-hydrogen',
          base_url: 'https://aiplatform.googleapis.com/v1/projects/demo/locations/global/endpoints/openapi',
          temperature: 0.4,
        },
        tools: [],
      },
    });
    renderAgentDetail('/agents/agent-1/general');

    expect(screen.getByRole('heading', { name: 'Vertex Agent' })).toBeInTheDocument();
    expect(screen.getByLabelText('Provider')).toHaveValue('vertex');
    expect(screen.getByLabelText('Model')).toHaveValue('google/gemini-4-hydrogen');

    await userEvent.click(screen.getByRole('tab', { name: 'Overview' }));
    expect(screen.getByText(/Google Vertex AI · google\/gemini-4-hydrogen/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: 'Work' }));
    await userEvent.click(screen.getByRole('radio', { name: /A specific Google Vertex AI model/ }));
    await waitFor(() => expect(screen.getByLabelText('Sub-agent model', { selector: 'select' })).toHaveValue('google/gemini-4-hydrogen'));
  });
});
