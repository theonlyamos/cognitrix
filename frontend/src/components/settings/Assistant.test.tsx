import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Proactivity } from '@/lib/proactive';
import { AssistantSettings } from './Assistant';

const getProactivity = vi.hoisted(() => vi.fn());
const saveProactivity = vi.hoisted(() => vi.fn());
const enableProactive = vi.hoisted(() => vi.fn());

vi.mock('@/lib/proactive', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/proactive')>()),
  getProactivity,
  saveProactivity,
  enableProactive,
}));

const proactivity = (overrides: Partial<Proactivity> = {}): Proactivity => ({
  level: 'balanced',
  question_timeout_action: 'recommended',
  quiet_start: '22:00',
  quiet_end: '08:00',
  max_pushes: 4,
  brief_time: '08:00',
  daily_tokens: 200_000,
  timezone: 'UTC',
  browser_timezone: 'UTC',
  muted: [],
  backoff: 1,
  week: { tokens: 12_000, pushes: 2, held: 1, runs: 5, skipped: 3 },
  today_tokens: 1_500,
  token_price: null,
  main_assistant: { id: 'a1', name: 'Assistant', primary: true, checkins: true, every_minutes: 60 },
  needs_setup: false,
  limits: { max_pushes: 20, daily_tokens: 2_000_000 },
  ...overrides,
});

function renderAssistant() {
  return render(
    <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <AssistantSettings />
    </MemoryRouter>,
  );
}

describe('AssistantSettings', () => {
  beforeEach(() => {
    getProactivity.mockReset();
    saveProactivity.mockReset();
    enableProactive.mockReset();
  });

  it('renders the question timeout setting and defaults to recommended', async () => {
    getProactivity.mockResolvedValue(proactivity());
    renderAssistant();

    const group = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    expect(within(group).getByRole('radio', { name: 'Use recommended' })).toHaveAttribute('aria-checked', 'true');
    expect(within(group).getByRole('radio', { name: 'Stop and wait' })).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByText(/times out after 60s, Cognitrix continues with the recommended options/i)).toBeVisible();
  });

  it('falls back to recommended when an older server omits question_timeout_action', async () => {
    const legacy = proactivity();
    delete (legacy as Partial<Proactivity>).question_timeout_action;
    getProactivity.mockResolvedValue(legacy);
    renderAssistant();

    const group = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    expect(within(group).getByRole('radio', { name: 'Use recommended' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByText(/times out after 60s, Cognitrix continues with the recommended options/i)).toBeVisible();
  });

  it('stays enabled when proactivity is off and saves question_timeout_action', async () => {
    const user = userEvent.setup();
    const initial = proactivity({ level: 'off', question_timeout_action: 'recommended' });
    const updated = proactivity({ level: 'off', question_timeout_action: 'wait' });
    getProactivity.mockResolvedValue(initial);
    saveProactivity.mockResolvedValue(updated);

    renderAssistant();

    const group = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    expect(screen.getByLabelText('Morning brief time')).toBeDisabled();

    const waitOption = within(group).getByRole('radio', { name: 'Stop and wait' });
    expect(waitOption).toBeEnabled();
    await user.click(waitOption);

    await waitFor(() => expect(saveProactivity).toHaveBeenCalledWith({ question_timeout_action: 'wait' }));
    expect(within(group).getByRole('radio', { name: 'Stop and wait' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByText(/pauses at the question card until you answer/i)).toBeVisible();
  });
});
