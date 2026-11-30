import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';
import { VoicePicker } from './Speaking';
import { liveServices, type SpeechProviderOption } from '@/lib/speech';

const fish: SpeechProviderOption = {
  id: 'fish', label: 'Fish Audio', ready: true, custom_voices: true,
  voices: ['a'.repeat(32)], voice_labels: { ['a'.repeat(32)]: 'My voice' },
};

function Picker({ start = '' }: { start?: string }) {
  const [value, setValue] = useState(start);
  return (
    <>
      <VoicePicker label="Voice" service={fish} value={value} onChange={setValue} />
      <output data-testid="value">{value}</output>
    </>
  );
}

describe('VoicePicker with Fish Audio', () => {
  it('shows voices by name and takes any voice id', () => {
    render(<Picker />);
    expect(screen.getByRole('option', { name: 'My voice' })).toBeInTheDocument();
    fireEvent.change(screen.getByRole('combobox'), { target: { value: '__other__' } });
    fireEvent.change(screen.getByLabelText('Voice id'), { target: { value: 'b'.repeat(32) } });
    expect(screen.getByTestId('value').textContent).toBe('b'.repeat(32));
  });

  it('shows a saved id that is not listed in the id box', () => {
    render(<Picker start={'c'.repeat(32)} />);
    expect((screen.getByLabelText('Voice id') as HTMLInputElement).value).toBe('c'.repeat(32));
  });

  it('never offers Fish Audio for talking live', () => {
    const openai = { id: 'openai', label: 'OpenAI', ready: true, voices: ['marin'] };
    expect(liveServices([openai, fish])).toEqual([openai]);
  });
});
