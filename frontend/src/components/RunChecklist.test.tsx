import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { RunChecklist } from '@/components/RunChecklist';
import { loadLanguage, setLanguage } from '@/lib/i18n';
import type { RunStep } from '@/lib/toolSummary';

afterEach(() => setLanguage(''));

const SAMPLE_STEPS: RunStep[] = [
  { title: 'Open app', status: 'done' },
  { title: 'Add item to cart', status: 'done' },
  { title: 'Fill shipping address', status: 'done' },
  { title: 'Verifying checkout in Chrome', status: 'in_progress' },
  { title: 'Confirm order receipt', status: 'pending' },
];

describe('RunChecklist', () => {
  it('renders null when steps are empty', () => {
    const { container } = render(<RunChecklist steps={[]} live={false} />);
    expect(container.firstChild).toBeNull();
  });

  it('shows compact progress bar and expands to show all step statuses', () => {
    render(<RunChecklist steps={SAMPLE_STEPS} live />);

    const toggle = screen.getByRole('button', { expanded: false });
    expect(toggle).toHaveTextContent('3/5');
    expect(toggle).toHaveTextContent('Verifying checkout in Chrome');
    expect(screen.queryByText('Open app')).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');

    expect(screen.getByText('Open app').closest('li')).toHaveAttribute('data-step-status', 'done');
    expect(screen.getByText('Confirm order receipt').closest('li')).toHaveAttribute('data-step-status', 'pending');
  });

  it('renders failed and skipped step statuses cleanly', () => {
    const steps: RunStep[] = [
      { title: 'Step one', status: 'done' },
      { title: 'Optional step', status: 'skipped' },
      { title: 'Deploy build', status: 'failed' },
    ];
    render(<RunChecklist steps={steps} live={false} />);

    const toggle = screen.getByRole('button');
    expect(toggle).toHaveTextContent('1/3');
    expect(toggle).toHaveTextContent('Deploy build');

    fireEvent.click(toggle);
    expect(screen.getByText('Optional step').closest('li')).toHaveAttribute('data-step-status', 'skipped');
    expect(screen.getByText('Optional step')).toHaveClass('line-through');
    const list = screen.getByRole('list');
    expect(list.querySelector('[data-step-status="failed"]')).toHaveTextContent('Deploy build');
    expect(within(list).getByText('Deploy build')).toHaveClass('break-words');
  });

  it('localizes "All steps complete" when all steps are done', async () => {
    const doneSteps: RunStep[] = [
      { title: 'Step one', status: 'done' },
      { title: 'Step two', status: 'done' },
    ];
    await loadLanguage('fr');
    setLanguage('fr');
    render(<RunChecklist steps={doneSteps} live={false} />);
    expect(screen.getByRole('button')).toHaveTextContent('Toutes les étapes sont terminées');
  });
});
