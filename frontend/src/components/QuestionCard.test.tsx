import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { QuestionCard, type QuestionRequest } from './QuestionCard';


const question = (overrides: Partial<QuestionRequest> = {}): QuestionRequest => ({
  request_id: 'question-1',
  session_id: 'session-1',
  prompt: 'How should I continue?',
  details: 'Choose the approach that best fits this run.',
  options: [
    { id: 'quick', label: 'Quick pass', description: 'Use the current context.' },
    { id: 'deep', label: 'Deep research', description: 'Gather additional sources.' },
  ],
  allow_free_text: false,
  recommended_option_id: 'deep',
  auto_submit_seconds: null,
  auto_submit_at: null,
  ...overrides,
});


describe('QuestionCard', () => {
  afterEach(() => vi.useRealTimers());

  it('directs a remote sign-in to its device without presenting a password field', () => {
    render(<QuestionCard question={question({
      answer_on_device: 'Laptop', secret: { name: 'account token', kind: 'token' },
    })} onAnswer={vi.fn()} onCancel={vi.fn()} onStopTimer={vi.fn()} />);
    expect(screen.getByText('Open this chat on Laptop to answer this request.')).toBeVisible();
    expect(screen.queryByLabelText('account token')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument();
  });

  it('starts on the recommendation and sends the picked option', async () => {
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question()}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    expect(screen.getByRole('group', { name: 'How should I continue?' })).toHaveClass('rounded-xl', 'border-line');
    expect(screen.getByText('recommended')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Deep research/i })).toHaveAttribute('aria-checked', 'true');
    await userEvent.click(screen.getByRole('radio', { name: /Quick pass/i }));
    expect(screen.getByRole('radio', { name: /Deep research/i })).toHaveAttribute('aria-checked', 'false');
    await userEvent.click(screen.getByRole('button', { name: 'Submit answer' }));
    expect(onAnswer).toHaveBeenCalledWith({ answers: [{ question_id: 'q1', option_ids: ['quick'] }] });
  });

  it('accepts free text and keeps mobile actions touch-sized', async () => {
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({ options: [], allow_free_text: true, recommended_option_id: null })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    await userEvent.type(screen.getByRole('textbox', { name: 'Your answer' }), 'Use a local model');
    const submit = screen.getByRole('button', { name: 'Submit answer' });
    expect(submit).toHaveClass('min-h-11', 'md:min-h-0');
    await userEvent.click(submit);
    expect(onAnswer).toHaveBeenCalledWith({ answers: [{ question_id: 'q1', text: 'Use a local model' }] });
  });

  it('counts down from the server deadline and applies the recommendation', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 60,
          auto_submit_at: '2026-07-20T12:01:00Z',
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    expect(screen.getByText(/Using recommendation in 60s/)).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(60_000); });
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(onAnswer).toHaveBeenCalledWith({
      answers: [{ question_id: 'q1', option_ids: ['deep'] }],
      auto_submitted: true,
    });
  });

  it('can stop the automatic choice without cancelling the question', async () => {
    const onStopTimer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 60,
          auto_submit_at: new Date(Date.now() + 60_000).toISOString(),
        })}
        onAnswer={vi.fn()}
        onCancel={vi.fn()}
        onStopTimer={onStopTimer}
      />,
    );

    await userEvent.click(screen.getByRole('button', { name: 'Stop countdown' }));
    expect(onStopTimer).toHaveBeenCalledTimes(1);
  });
  it('walks through several questions with multiple choice, something else and skip', async () => {
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          questions: [
            { id: 'db', prompt: 'Which database?', short: 'Database', options: [
              { id: 'sqlite', label: 'SQLite' }, { id: 'pg', label: 'Postgres' },
            ], recommended_option_id: 'sqlite' },
            { id: 'auth', prompt: 'Which sign-ins?', multiple: true, options: [
              { id: 'google', label: 'Google' }, { id: 'github', label: 'GitHub' },
            ], recommended_option_ids: ['google'] },
            { id: 'name', prompt: 'What should it be called?', options: [], allow_free_text: true },
            { id: 'icon', prompt: 'Which icon?', options: [{ id: 'a', label: 'A' }] },
          ],
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    expect(screen.getByText('Question 1 of 4')).toBeInTheDocument();
    // "Something else" replaces the pick with typed words.
    await userEvent.click(screen.getByRole('button', { name: 'Something else…' }));
    await userEvent.type(screen.getByRole('textbox', { name: 'Your answer' }), 'MySQL');
    expect(screen.getByRole('radio', { name: /SQLite/ })).toHaveAttribute('aria-checked', 'false');
    await userEvent.click(screen.getByRole('button', { name: 'Next' }));

    expect(screen.getByText('Which sign-ins?')).toBeInTheDocument();
    expect(screen.getByText('Pick any · 1 selected')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('checkbox', { name: /GitHub/ }));
    expect(screen.getByText('Pick any · 2 selected')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Next' }));

    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
    await userEvent.type(screen.getByRole('textbox', { name: 'Your answer' }), 'Ledgerly{Enter}');

    expect(screen.getByText('Which icon?')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(screen.getByRole('textbox', { name: 'Your answer' })).toHaveValue('Ledgerly');
    await userEvent.click(screen.getByRole('button', { name: 'Next' }));
    await userEvent.click(screen.getByRole('button', { name: 'Skip' }));

    expect(onAnswer).toHaveBeenCalledWith({ answers: [
      { question_id: 'db', text: 'MySQL' },
      { question_id: 'auth', option_ids: ['google', 'github'] },
      { question_id: 'name', text: 'Ledgerly' },
      { question_id: 'icon', skipped: true },
    ] });
  });

  it('picks with number keys', async () => {
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(<QuestionCard question={question()} onAnswer={onAnswer} onCancel={vi.fn()} onStopTimer={vi.fn()} />);
    screen.getByRole('radio', { name: /Quick pass/i }).focus();
    await userEvent.keyboard('2');
    expect(screen.getByRole('radio', { name: /Deep research/i })).toHaveAttribute('aria-checked', 'true');
    await userEvent.keyboard('1{Enter}');
    expect(onAnswer).toHaveBeenCalledWith({ answers: [{ question_id: 'q1', option_ids: ['quick'] }] });
  });

  it('cancels the question', async () => {
    const onCancel = vi.fn().mockResolvedValue(undefined);
    render(<QuestionCard question={question()} onAnswer={vi.fn()} onCancel={onCancel} onStopTimer={vi.fn()} />);
    await userEvent.click(screen.getByRole('button', { name: 'Cancel question' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
  });
  it('leaves Enter on other buttons alone', async () => {
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    const onCancel = vi.fn().mockResolvedValue(undefined);
    render(<QuestionCard question={question()} onAnswer={onAnswer} onCancel={onCancel} onStopTimer={vi.fn()} />);
    screen.getByRole('button', { name: 'Cancel question' }).focus();
    await userEvent.keyboard('{Enter}');
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('auto-submits recommended answers for all questions on a multi-question card', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 30,
          auto_submit_at: '2026-07-20T12:00:30Z',
          questions: [
            {
              id: 'db',
              prompt: 'Which database?',
              options: [{ id: 'sqlite', label: 'SQLite' }, { id: 'pg', label: 'Postgres' }],
              recommended_option_id: 'sqlite',
            },
            {
              id: 'auth',
              prompt: 'Which sign-ins?',
              multiple: true,
              options: [{ id: 'google', label: 'Google' }, { id: 'github', label: 'GitHub' }],
              recommended_option_ids: ['google', 'github'],
            },
          ],
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    expect(screen.getByText(/Using recommendation in 30s/)).toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(30_000); });
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(onAnswer).toHaveBeenCalledWith({
      answers: [
        { question_id: 'db', option_ids: ['sqlite'] },
        { question_id: 'auth', option_ids: ['google', 'github'] },
      ],
      auto_submitted: true,
    });
  });

  it('suppresses the countdown when only some questions have recommendations', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 30,
          auto_submit_at: '2026-07-20T12:00:30Z',
          questions: [
            {
              id: 'db',
              prompt: 'Which database?',
              options: [{ id: 'sqlite', label: 'SQLite' }, { id: 'pg', label: 'Postgres' }],
              recommended_option_id: 'sqlite',
            },
            {
              id: 'name',
              prompt: 'Project name?',
              options: [],
              allow_free_text: true,
            },
          ],
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    expect(screen.queryByRole('timer')).not.toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(35_000); });
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('does not fire auto-submit when a manual submit is already in flight across the deadline', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    let resolveManual!: () => void;
    const onAnswer = vi.fn().mockImplementationOnce(() => new Promise<void>((resolve) => { resolveManual = resolve; }));
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 10,
          auto_submit_at: '2026-07-20T12:00:10Z',
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    act(() => {
      screen.getByRole('radio', { name: /Quick pass/i }).click();
    });
    act(() => {
      screen.getByRole('button', { name: 'Submit answer' }).click();
    });
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(onAnswer).toHaveBeenCalledWith({ answers: [{ question_id: 'q1', option_ids: ['quick'] }] });

    await act(async () => { vi.advanceTimersByTime(15_000); });
    expect(onAnswer).toHaveBeenCalledTimes(1);

    await act(async () => { resolveManual(); });
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(onAnswer).toHaveBeenCalledTimes(1);
  });

  it('removes the countdown timer after stopTimer resolves and never auto-submits', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    const onStopTimer = vi.fn().mockResolvedValue(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 10,
          auto_submit_at: '2026-07-20T12:00:10Z',
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={onStopTimer}
      />,
    );

    expect(screen.getByRole('timer')).toBeInTheDocument();
    await act(async () => {
      screen.getByRole('button', { name: 'Stop countdown' }).click();
    });
    expect(onStopTimer).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('timer')).not.toBeInTheDocument();

    await act(async () => { vi.advanceTimersByTime(15_000); });
    expect(screen.queryByRole('timer')).not.toBeInTheDocument();
    expect(onAnswer).not.toHaveBeenCalled();
  });

  it('recovers from auto-submit rejection without a 250ms retry storm and allows manual retry', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-07-20T12:00:00Z'));
    const onAnswer = vi.fn()
      .mockRejectedValueOnce(new Error('network error'))
      .mockResolvedValueOnce(undefined);
    render(
      <QuestionCard
        question={question({
          auto_submit_seconds: 5,
          auto_submit_at: '2026-07-20T12:00:05Z',
        })}
        onAnswer={onAnswer}
        onCancel={vi.fn()}
        onStopTimer={vi.fn()}
      />,
    );

    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(onAnswer).toHaveBeenCalledTimes(1);
    expect(onAnswer).toHaveBeenLastCalledWith({
      answers: [{ question_id: 'q1', option_ids: ['deep'] }],
      auto_submitted: true,
    });
    expect(screen.getByText('The automatic answer could not be sent. Choose an option to continue.')).toBeVisible();

    // Advance well past several 250ms ticks: must NOT retry automatically.
    await act(async () => { vi.advanceTimersByTime(2_500); });
    expect(onAnswer).toHaveBeenCalledTimes(1);

    // User can manually submit afterward.
    const submitBtn = screen.getByRole('button', { name: 'Submit answer' });
    expect(submitBtn).toBeEnabled();
    await act(async () => { submitBtn.click(); });
    expect(onAnswer).toHaveBeenCalledTimes(2);
    expect(onAnswer).toHaveBeenLastCalledWith({
      answers: [{ question_id: 'q1', option_ids: ['deep'] }],
    });
  });
});
