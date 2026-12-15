export interface ChangedFileEntry {
  path: string;
  full_path: string;
}

export interface ChangedFileSource {
  key: string;
  files: ChangedFileEntry[];
}

export interface MatchedChangedFile {
  source: string;
  path: string;
}

/** Normalize a local file link path for matching against chatChanges entries. */
export function normalizeFileLinkPath(rawPath: string): string {
  let p = rawPath.trim().replace(/\\/g, '/');
  p = p.replace(/#L\d+(?:-L?\d+)?$/i, '');
  p = p.replace(/:\d+(?::\d+)?$/, '');
  p = p.replace(/\/+/g, '/');
  p = p.replace(/(^|\/)(?:\.\/)+/g, '$1');
  p = p.replace(/^\/+/, '');
  p = p.replace(/\/+$/, '');
  return p;
}

/** True for a rooted path (/x, \\host\x or C:/x): it names one definite location. */
function isAbsolutePath(rawPath: string): boolean {
  return /^\s*(?:[\\/]|[a-z]:[\\/])/i.test(rawPath);
}

interface IndexedEntry {
  source: string;
  fullPath: string;
  normFull: string;
  normRel: string;
  normFullLower: string;
  normRelLower: string;
  fullAbs: boolean;
}

/** Changed files normalized once; build with indexChangedFiles and memoize per changes payload. */
export interface ChangedFileIndex {
  entries: IndexedEntry[];
}

export function indexChangedFiles(sources: ChangedFileSource[] | null | undefined): ChangedFileIndex {
  const entries: IndexedEntry[] = [];
  for (const src of sources ?? []) {
    for (const file of src.files) {
      const normFull = normalizeFileLinkPath(file.full_path);
      const normRel = normalizeFileLinkPath(file.path);
      entries.push({
        source: src.key,
        fullPath: file.full_path,
        normFull,
        normRel,
        normFullLower: normFull.toLowerCase(),
        normRelLower: normRel.toLowerCase(),
        fullAbs: isAbsolutePath(file.full_path),
      });
    }
  }
  return { entries };
}

/**
 * Length of the overlap when one path is a whole-segment tail of the other, or 0.
 * An absolute link is a definite location, so it can't be a tail of a longer
 * entry, never suffix-matches another absolute path (different files), and only
 * matches a relative entry's tail when that tail has 2+ segments: a lone
 * basename ("README.md") is too weak to tie an unrelated absolute path to it.
 */
function suffixMatchLength(clean: string, cleanAbs: boolean, norm: string, normAbs: boolean): number {
  if (!norm) return 0;
  if (!cleanAbs && norm.endsWith(`/${clean}`)) return clean.length;
  if (clean.endsWith(`/${norm}`)) {
    if (!cleanAbs) return norm.length;
    if (!normAbs && norm.includes('/')) return norm.length;
  }
  return 0;
}

function scoreEntry(e: IndexedEntry, clean: string, cleanAbs: boolean, lower: boolean): number {
  return Math.max(
    suffixMatchLength(clean, cleanAbs, lower ? e.normFullLower : e.normFull, e.fullAbs),
    suffixMatchLength(clean, cleanAbs, lower ? e.normRelLower : e.normRel, false),
  );
}

/**
 * Match a markdown file link path against changed files in strict priority order:
 * 1. Exact full path
 * 2. Case-insensitive full path
 * 3. Exact relative path (case-sensitive, then case-insensitive if unambiguous)
 * 4. Longest whole-segment suffix match only when unambiguous
 */
export function matchChangedFile(
  sourcesOrIndex: ChangedFileSource[] | ChangedFileIndex | null | undefined,
  rawPath: string,
): MatchedChangedFile | null {
  if (!sourcesOrIndex) return null;
  const { entries } = Array.isArray(sourcesOrIndex) ? indexChangedFiles(sourcesOrIndex) : sourcesOrIndex;
  if (!entries.length) return null;
  const clean = normalizeFileLinkPath(rawPath);
  if (!clean) return null;
  const cleanLower = clean.toLowerCase();
  const cleanAbs = isAbsolutePath(rawPath);
  const hit = (e: IndexedEntry): MatchedChangedFile => ({ source: e.source, path: e.fullPath });

  // Pass 1: exact full path.
  for (const e of entries) {
    if (e.normFull && clean === e.normFull) return hit(e);
  }

  // Pass 2: case-insensitive full path.
  for (const e of entries) {
    if (e.normFullLower && cleanLower === e.normFullLower) return hit(e);
  }

  // Pass 3: exact relative path (case-sensitive first, then case-insensitive if unambiguous).
  const exactRel = entries.filter((e) => e.normRel && clean === e.normRel);
  if (exactRel.length === 1) return hit(exactRel[0]);
  if (exactRel.length > 1) return null;

  const ciRel = entries.filter((e) => e.normRelLower && cleanLower === e.normRelLower);
  if (ciRel.length === 1) return hit(ciRel[0]);
  if (ciRel.length > 1) return null;

  // Pass 4: longest suffix match only when unambiguous (case-sensitive first, then case-insensitive).
  const pickLongestUnambiguous = (lower: boolean): { match: MatchedChangedFile | null; any: boolean } => {
    let bestLen = 0;
    let winners: IndexedEntry[] = [];
    for (const e of entries) {
      const len = scoreEntry(e, lower ? cleanLower : clean, cleanAbs, lower);
      if (len <= 0) continue;
      if (len > bestLen) {
        bestLen = len;
        winners = [e];
      } else if (len === bestLen && !winners.some((w) => w.source === e.source && w.fullPath === e.fullPath)) {
        winners.push(e);
      }
    }
    return { match: winners.length === 1 ? hit(winners[0]) : null, any: winners.length > 0 };
  };

  const cs = pickLongestUnambiguous(false);
  // A case-sensitive tie is ambiguous: don't let case-insensitive break it arbitrarily.
  if (cs.any) return cs.match;
  return pickLongestUnambiguous(true).match;
}
