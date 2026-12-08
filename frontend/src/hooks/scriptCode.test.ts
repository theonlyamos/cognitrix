import { describe, expect, it } from 'vitest';
import { scriptCode, type ApprovalRequest } from './useApprovalResponse';

const base: ApprovalRequest = { request_id: 'r1', tool_name: 'Run Page Script', risk_level: 'medium' };

describe('page script approval card', () => {
  it('shows the code of a page script in the person\'s browser', () => {
    expect(scriptCode({ ...base, categories: ['browser_script'], params: { code: '  return 1\n' } })).toBe('return 1');
  });
  it('shows nothing for other approvals', () => {
    expect(scriptCode({ ...base, categories: ['sandbox_computer'], params: { code: 'return 1' } })).toBe('');
    expect(scriptCode({ ...base, categories: ['browser_script'], params: { code: 5 } })).toBe('');
  });
});
