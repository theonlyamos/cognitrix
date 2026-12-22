import { useState } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ModelPicker from '@/components/ModelPicker';
import { clearModelCache } from '@/lib/liveModels';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

function Harness({ provider = 'openai', initial = 'gpt-5.5', provisional = false }: { provider?: string; initial?: string; provisional?: boolean }) {
  const [value, setValue] = useState(initial);
  return (
    <>
      <ModelPicker provider={provider} value={value} onChange={setValue} ariaLabel="Model" provisional={provisional} />
      <output data-testid="value">{value}</output>
    </>
  );
}

describe('ModelPicker', () => {
  beforeEach(() => {
    clearModelCache();
    apiGet.mockReset().mockResolvedValue({ data: { models: ['gpt-5.5', 'gpt-5-account-only'], live: true } });
  });

  it('lists recent models, then models from the account, then Custom', async () => {
    render(<Harness />);
    const select = screen.getByRole('combobox', { name: 'Model' });
    expect(select).toHaveValue('gpt-5.5');
    expect(screen.getByRole('group', { name: 'Recent' })).toBeInTheDocument();
    expect(await screen.findByRole('option', { name: 'GPT-5 Account Only' })).toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/providers/openai/models');
    // Recent models aren't repeated in the account group.
    expect(screen.getAllByRole('option', { name: 'GPT-5.5' })).toHaveLength(1);
    expect(screen.getByRole('option', { name: 'Custom…' })).toBeInTheDocument();
  });

  it('takes any model name through Custom', async () => {
    render(<Harness />);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Model' }), '__custom__');
    const input = screen.getByLabelText('Custom model name');
    await userEvent.type(input, 'my-finetune');
    expect(screen.getByTestId('value')).toHaveTextContent('my-finetune');
  });

  it('shows a saved model it does not know as a custom name', async () => {
    render(<Harness initial="old-model-1" />);
    expect(screen.getByLabelText('Custom model name')).toHaveValue('old-model-1');
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
  });

  it('hides built-in models the provider has retired or no longer lists', async () => {
    apiGet.mockResolvedValue({
      data: {
        models: ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-5.5'],
        names: { 'gpt-6.3-astra': 'GPT-6.3 Astra (new)' },
        retired: { 'gpt-6.2-astra': '2027-01-14' },
        complete: true,
        live: true,
      },
    });
    render(<Harness initial="gpt-6.1-sol" />);
    expect(await screen.findByRole('option', { name: 'GPT-6.3 Astra (new)' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'GPT-6.2 Astra' })).not.toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'GPT-5.6 Terra' })).not.toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'GPT-6.2 Sol' })).toBeInTheDocument();
    // The model already picked stays, even when the provider dropped it.
    expect(screen.getByRole('combobox', { name: 'Model' })).toHaveValue('gpt-6.1-sol');
  });

  it('keeps built-in models when the list is partial', async () => {
    apiGet.mockResolvedValue({ data: { models: ['openai/gpt-6.3-astra'], retired: { 'x-ai/grok-4.7': '2027-01-01' }, live: true } });
    render(<Harness provider="openrouter" initial="" />);
    expect(await screen.findByRole('option', { name: 'GPT-6.3 Astra' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Gemini 4 Hydrogen' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'Grok 4.7' })).not.toBeInTheDocument();
  });

  it('replaces a retired default on a new draft but keeps a saved model', async () => {
    apiGet.mockResolvedValue({
      data: { models: ['gpt-6.3-astra', 'gpt-6.2-sol'], retired: { 'gpt-6.2-astra': '2027-01-14' }, complete: true, live: true },
    });
    const { unmount } = render(<Harness initial="gpt-6.2-astra" provisional />);
    await waitFor(() => expect(screen.getByTestId('value').textContent).not.toBe('gpt-6.2-astra'));
    expect(screen.queryByRole('option', { name: 'GPT-6.2 Astra' })).not.toBeInTheDocument();
    unmount();
    render(<Harness initial="gpt-6.2-astra" />);
    expect(await screen.findByRole('option', { name: 'GPT-6.3 Astra' })).toBeInTheDocument();
    expect(screen.getByTestId('value')).toHaveTextContent('gpt-6.2-astra');
  });

  it('waits for the settled list before changing a new draft default', async () => {
    apiGet.mockResolvedValueOnce({ data: { models: ['gpt-6.2-sol'], complete: true, live: true, updating: true } })
      .mockResolvedValue({ data: { models: ['gpt-6.2-sol', 'gpt-5.5'], complete: true, live: true } });
    render(<Harness initial="gpt-5.5" provisional />);
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2), { timeout: 4000 });
    expect(await screen.findByRole('option', { name: 'GPT-5.5' })).toBeInTheDocument();
    expect(screen.getByTestId('value')).toHaveTextContent('gpt-5.5');
  });

  it('offers no built-in models when a complete list comes back empty', async () => {
    apiGet.mockResolvedValue({ data: { models: [], complete: true, live: true } });
    render(<Harness initial="" />);
    await waitFor(() => expect(screen.queryByRole('option', { name: 'GPT-6.2 Sol' })).not.toBeInTheDocument());
  });

  it('still works when the live list fails', async () => {
    apiGet.mockRejectedValue(new Error('offline'));
    render(<Harness />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    expect(screen.getByRole('combobox', { name: 'Model' })).toHaveValue('gpt-5.5');
  });
});
