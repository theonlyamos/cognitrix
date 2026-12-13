import { describe, expect, it } from 'vitest';
import { adoptUntouched, changedFields, parseRepo, type ProjectInput } from './projects';

const base: ProjectInput = {
  name: 'Site', instructions: 'old', folders: [],
  repos: [{ repo: 'octo/hello', branch: '', default_branch: 'main', private: false, can_push: true }],
};

describe('project settings form', () => {
  it('sends only the fields edited here', () => {
    expect(changedFields({ ...base, name: 'New' }, base)).toEqual({ name: 'New' });
    // A repository's saved details aren't an edit; its name or base branch are.
    const same = { ...base, repos: [{ repo: 'OCTO/hello', branch: '' }] };
    expect(changedFields(same, base)).toEqual({});
    const moved = { ...base, repos: [{ repo: 'octo/hello', branch: 'dev' }] };
    expect(Object.keys(changedFields(moved, base))).toEqual(['repos']);
  });

  it('takes fields not edited here from the server', () => {
    const fresh = { ...base, instructions: 'set by an agent', repos: [{ ...base.repos![0], can_push: false }] };
    const edited = adoptUntouched({ ...base, name: 'Mine' }, base, fresh);
    expect(edited.name).toBe('Mine');
    expect(edited.instructions).toBe('set by an agent');
    expect(edited.repos![0].can_push).toBe(false);
  });
});

describe('parseRepo', () => {
  it('reads links with a query or a fragment', () => {
    expect(parseRepo('https://github.com/octo/hello?tab=readme-ov-file')).toBe('octo/hello');
    expect(parseRepo('https://github.com/octo/hello#readme')).toBe('octo/hello');
    expect(parseRepo('octo/hello')).toBe('octo/hello');
    expect(parseRepo('hello')).toBe('');
  });
});
