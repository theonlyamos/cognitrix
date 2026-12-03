import { tr } from '@/lib/i18n';
import type { UpdateProgress } from '@/lib/desktop';

const MB = 1024 * 1024;
const megabytes = (bytes: number) => (bytes / MB).toFixed(bytes < 100 * MB ? 1 : 0);

/** "Downloading the update: 12.4 MB of 85 MB (14%)" and how full the bar is (null = size unknown). */
export function describeUpdateProgress(p: UpdateProgress): { text: string; percent: number | null } {
  if (p.phase === 'installing') return { text: tr('ui.settings.updates.installingVersion', { version: p.version }), percent: 100 };
  if (p.total && p.total > 0) {
    const percent = Math.min(100, Math.floor((p.downloaded / p.total) * 100));
    return {
      text: tr('ui.settings.updates.downloadingOf', { done: megabytes(p.downloaded), total: megabytes(p.total), percent }),
      percent,
    };
  }
  return { text: tr('ui.settings.updates.downloadingSoFar', { done: megabytes(p.downloaded) }), percent: null };
}
