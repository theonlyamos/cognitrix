import { describe, expect, it } from 'vitest';
import { matchChangedFile, normalizeFileLinkPath, type ChangedFileSource } from './changedFileMatch';

describe('normalizeFileLinkPath', () => {
  it('normalizes slashes, strips line suffixes, leading ./, and leading /', () => {
    expect(normalizeFileLinkPath('/repo/src/App.tsx#L10-L20')).toBe('repo/src/App.tsx');
    expect(normalizeFileLinkPath('///repo//src\\App.tsx:42:5')).toBe('repo/src/App.tsx');
    expect(normalizeFileLinkPath('./frontend/README.md')).toBe('frontend/README.md');
  });
});

describe('matchChangedFile', () => {
  const sources: ChangedFileSource[] = [
    {
      key: 'repo',
      files: [
        { path: 'README.md', full_path: '/repo/README.md' },
        { path: 'frontend/README.md', full_path: '/repo/frontend/README.md' },
        { path: 'frontend/src/pages/Home.tsx', full_path: '/repo/frontend/src/pages/Home.tsx' },
        { path: 'packages/a/index.ts', full_path: '/repo/packages/a/index.ts' },
        { path: 'packages/b/index.ts', full_path: '/repo/packages/b/index.ts' },
      ],
    },
  ];

  it('prefers exact full path (pass 1) and strips leading /', () => {
    expect(matchChangedFile(sources, '/repo/frontend/README.md')).toEqual({
      source: 'repo',
      path: '/repo/frontend/README.md',
    });
    expect(matchChangedFile(sources, 'repo/frontend/README.md')).toEqual({
      source: 'repo',
      path: '/repo/frontend/README.md',
    });
  });

  it('matches case-insensitive full path (pass 2)', () => {
    expect(matchChangedFile(sources, '/REPO/FRONTEND/SRC/PAGES/home.tsx')).toEqual({
      source: 'repo',
      path: '/repo/frontend/src/pages/Home.tsx',
    });
  });

  it('matches exact relative path (pass 3) so frontend/README.md does not open root README.md', () => {
    expect(matchChangedFile(sources, 'frontend/README.md')).toEqual({
      source: 'repo',
      path: '/repo/frontend/README.md',
    });
    expect(matchChangedFile(sources, '/frontend/README.md')).toEqual({
      source: 'repo',
      path: '/repo/frontend/README.md',
    });
    expect(matchChangedFile(sources, 'README.md')).toEqual({
      source: 'repo',
      path: '/repo/README.md',
    });
  });

  it('picks the longest suffix when unambiguous (pass 4)', () => {
    expect(matchChangedFile(sources, '/sandbox/work/frontend/README.md')).toEqual({
      source: 'repo',
      path: '/repo/frontend/README.md',
    });
    expect(matchChangedFile(sources, 'pages/Home.tsx')).toEqual({
      source: 'repo',
      path: '/repo/frontend/src/pages/Home.tsx',
    });
  });

  it('returns null when suffix match is ambiguous', () => {
    expect(matchChangedFile(sources, 'index.ts')).toBeNull();
  });
});
