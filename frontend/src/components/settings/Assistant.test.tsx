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

  it('disables Segmented controls while saving and re-enables them once resolved', async () => {
    const user = userEvent.setup();
    const initial = proactivity({ level: 'balanced', question_timeout_action: 'recommended' });
    const updated = proactivity({ level: 'balanced', question_timeout_action: 'wait' });
    let resolveSave!: (value: Proactivity) => void;
    getProactivity.mockResolvedValue(initial);
    saveProactivity.mockImplementationOnce(() => new Promise<Proactivity>((resolve) => { resolveSave = resolve; }));

    renderAssistant();

    const timeoutGroup = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    const levelGroup = screen.getByRole('radiogroup', { name: 'How proactive' });
    const waitOption = within(timeoutGroup).getByRole('radio', { name: 'Stop and wait' });
    const recommendedOption = within(timeoutGroup).getByRole('radio', { name: 'Use recommended' });

    await user.click(waitOption);
    expect(waitOption).toBeDisabled();
    expect(recommendedOption).toBeDisabled();
    expect(within(levelGroup).getByRole('radio', { name: 'Off' })).toBeDisabled();

    resolveSave(updated);
    await waitFor(() => expect(waitOption).toBeEnabled());
    expect(waitOption).toHaveAttribute('aria-checked', 'true');
  });

  it('ignores re-clicks on the already-selected Segmented option without discarding form edits', async () => {
    const user = userEvent.setup();
    getProactivity.mockResolvedValue(proactivity({ level: 'balanced', question_timeout_action: 'recommended' }));

    renderAssistant();

    const timeoutGroup = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    const levelGroup = screen.getByRole('radiogroup', { name: 'How proactive' });
    const briefInput = screen.getByLabelText('Morning brief time');

    await user.clear(briefInput);
    await user.type(briefInput, '09:30');
    expect(briefInput).toHaveValue('09:30');

    await user.click(within(timeoutGroup).getByRole('radio', { name: 'Use recommended' }));
    await user.click(within(levelGroup).getByRole('radio', { name: 'Balanced' }));

    expect(saveProactivity).not.toHaveBeenCalled();
    expect(briefInput).toHaveValue('09:30');
  });

  it('retains the prior selection and shows an error when saving fails', async () => {
    const user = userEvent.setup();
    getProactivity.mockResolvedValue(proactivity({ level: 'balanced', question_timeout_action: 'recommended' }));
    saveProactivity.mockRejectedValueOnce(new Error('server unavailable'));

    renderAssistant();

    const timeoutGroup = await screen.findByRole('radiogroup', { name: 'When a question times out' });
    await user.click(within(timeoutGroup).getByRole('radio', { name: 'Stop and wait' }));

    expect(await screen.findByRole('alert')).toBeVisible();
    expect(within(timeoutGroup).getByRole('radio', { name: 'Use recommended' })).toHaveAttribute('aria-checked', 'true');
    expect(within(timeoutGroup).getByRole('radio', { name: 'Stop and wait' })).toHaveAttribute('aria-checked', 'false');
    expect(within(timeoutGroup).getByRole('radio', { name: 'Stop and wait' })).toBeEnabled();
  });
});
