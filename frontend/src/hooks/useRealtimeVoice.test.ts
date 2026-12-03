import { describe, expect, it } from 'vitest';
import { approvalToolResult, fromPcm16, toPcm16 } from '@/hooks/useRealtimeVoice';
import { getLiveVoicePrefs, setLiveVoicePrefs } from '@/lib/liveVoice';

describe('realtime voice', () => {
  it('turns samples into 16-bit PCM and back', () => {
    const pcm = toPcm16(new Float32Array([0, 0.5, -0.5, 1, -1, 2]));
    expect(Array.from(new Int16Array(pcm))).toEqual([0, 16383, -16384, 32767, -32768, 32767]);
    const back = fromPcm16(pcm);
    expect(back[1]).toBeCloseTo(0.5, 3);
    expect(back[4]).toBe(-1);
  });

  it('passes an approval on only when the person said the same', () => {
    expect(approvalToolResult(true, 'yes go ahead').result).toBe('yes');
    expect(approvalToolResult(false, 'no thanks').result).toBe('no');
    expect(approvalToolResult(true, 'no').result).toBeNull();
    expect(approvalToolResult(true, 'hmm what is it').result).toBeNull();
    const high = approvalToolResult(true, 'yes', 'high');
    expect(high.result).toBeNull();
    expect(high.output).toContain('approve');
    expect(approvalToolResult(true, 'approve', 'high').result).toBe('yes');
  });

  it('defaults to the live model and keeps the service and model picked', () => {
    localStorage.removeItem('liveVoicePrefs');
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'realtime', liveProvider: '', liveModel: '' });
    setLiveVoicePrefs({ engine: 'classic', liveProvider: 'google', liveModel: 'gemini-4-live' });
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'classic', liveProvider: 'google', liveModel: 'gemini-4-live' });
    localStorage.setItem('liveVoicePrefs', JSON.stringify({ engine: 'x', liveProvider: 'fish' }));
    expect(getLiveVoicePrefs()).toMatchObject({ engine: 'realtime', liveProvider: '' });
  });
});
