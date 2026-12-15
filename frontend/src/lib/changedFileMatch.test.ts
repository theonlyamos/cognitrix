import { describe, expect, it } from 'vitest';
import { indexChangedFiles, matchChangedFile, normalizeFileLinkPath, type ChangedFileSource } from './changedFileMatch';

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

describe('matchChangedFile suffix tightening', () => {
  const sources: ChangedFileSource[] = [
    {
      key: 'repo',
      files: [
        { path: 'README.md', full_path: '/repo/README.md' },
        { path: 'src/app.ts', full_path: '/repo/src/app.ts' },
      ],
    },
  ];

  it('does not tie an unrelated absolute path to a changed file by basename alone', () => {
    expect(matchChangedFile(sources, '/home/other/README.md')).toBeNull();
    expect(matchChangedFile(sources, 'C:\\Users\\me\\README.md')).toBeNull();
  });

  it('does not suffix-match two different absolute paths', () => {
    expect(matchChangedFile([{ key: 'k', files: [{ path: '', full_path: '/a/b/c.ts' }] }], '/x/a/b/c.ts')).toBeNull();
  });

  it('still matches a multi-segment relative tail of an absolute link', () => {
    expect(matchChangedFile(sources, '/sandbox/work/src/app.ts')).toEqual({ source: 'repo', path: '/repo/src/app.ts' });
  });

  it('matches relative and ./ links, and accepts a pre-built index', () => {
    const index = indexChangedFiles(sources);
    expect(matchChangedFile(index, './src/./app.ts:12')).toEqual({ source: 'repo', path: '/repo/src/app.ts' });
    expect(matchChangedFile(index, 'app.ts')).toEqual({ source: 'repo', path: '/repo/src/app.ts' });
    expect(matchChangedFile(indexChangedFiles([]), 'app.ts')).toBeNull();
  });
});
