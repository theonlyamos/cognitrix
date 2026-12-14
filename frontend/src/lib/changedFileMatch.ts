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
  p = p.replace(/^\.\//, '');
  p = p.replace(/^\/+/, '');
  p = p.replace(/\/+/g, '/');
  return p;
}

function suffixMatchLength(clean: string, normFull: string, normRel: string): number {
  let best = 0;
  if (normFull && normFull.endsWith(`/${clean}`)) best = Math.max(best, clean.length);
  if (normFull && clean.endsWith(`/${normFull}`)) best = Math.max(best, normFull.length);
  if (normRel && normRel.endsWith(`/${clean}`)) best = Math.max(best, clean.length);
  if (normRel && clean.endsWith(`/${normRel}`)) best = Math.max(best, normRel.length);
  return best;
}

/**
 * Match a markdown file link path against changed files in strict priority order:
 * 1. Exact full path
 * 2. Case-insensitive full path
 * 3. Exact relative path (case-sensitive, then case-insensitive if unambiguous)
 * 4. Longest suffix match only when unambiguous
 */
export function matchChangedFile(
  sources: ChangedFileSource[] | null | undefined,
  rawPath: string,
): MatchedChangedFile | null {
  if (!sources?.length) return null;
  const clean = normalizeFileLinkPath(rawPath);
  if (!clean) return null;
  const cleanLower = clean.toLowerCase();

  const entries: Array<{
    source: string;
    fullPath: string;
    normFull: string;
    normRel: string;
    normFullLower: string;
    normRelLower: string;
  }> = [];

  for (const src of sources) {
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
      });
    }
  }

  // Pass 1: exact full path.
  for (const e of entries) {
    if (e.normFull && clean === e.normFull) {
      return { source: e.source, path: e.fullPath };
    }
  }

  // Pass 2: case-insensitive full path.
  for (const e of entries) {
    if (e.normFullLower && cleanLower === e.normFullLower) {
      return { source: e.source, path: e.fullPath };
    }
  }

  // Pass 3: exact relative path (case-sensitive first, then case-insensitive if unambiguous).
  const exactRel = entries.filter((e) => e.normRel && clean === e.normRel);
  if (exactRel.length === 1) {
    return { source: exactRel[0].source, path: exactRel[0].fullPath };
  }
  if (exactRel.length > 1) return null;

  const ciRel = entries.filter((e) => e.normRelLower && cleanLower === e.normRelLower);
  if (ciRel.length === 1) {
    return { source: ciRel[0].source, path: ciRel[0].fullPath };
  }
  if (ciRel.length > 1) return null;

  // Pass 4: longest suffix match only when unambiguous (case-sensitive first, then case-insensitive).
  const pickLongestUnambiguous = (scoreOf: (e: (typeof entries)[number]) => number): MatchedChangedFile | null => {
    let bestLen = 0;
    let winners: MatchedChangedFile[] = [];
    for (const e of entries) {
      const len = scoreOf(e);
      if (len <= 0) continue;
      if (len > bestLen) {
        bestLen = len;
        winners = [{ source: e.source, path: e.fullPath }];
      } else if (len === bestLen) {
        if (!winners.some((w) => w.source === e.source && w.path === e.fullPath)) {
          winners.push({ source: e.source, path: e.fullPath });
        }
      }
    }
    return winners.length === 1 ? winners[0] : null;
  };

  const csBest = pickLongestUnambiguous((e) => suffixMatchLength(clean, e.normFull, e.normRel));
  if (csBest) return csBest;

  // If case-sensitive had an ambiguous tie, do not let case-insensitive break it arbitrarily.
  let hasCsMatch = false;
  for (const e of entries) {
    if (suffixMatchLength(clean, e.normFull, e.normRel) > 0) {
      hasCsMatch = true;
      break;
    }
  }
  if (hasCsMatch) return null;

  return pickLongestUnambiguous((e) => suffixMatchLength(cleanLower, e.normFullLower, e.normRelLower));
}
