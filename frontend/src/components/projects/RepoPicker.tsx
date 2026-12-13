import { useEffect, useId, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { FolderGit2, Lock, Plus, X } from 'lucide-react';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { tr } from '@/lib/i18n';
import { listGithubRepos, parseRepo, type GithubRepoChoice, type ProjectRepo } from '@/lib/projects';
import { cn } from '@/lib/utils';

const MAX_REPOS = 10;
const SUGGESTIONS = 6;

/** The project's GitHub repositories: pick from the person's own, or paste owner/name or a link. */
export default function RepoPicker({ repos, onChange }: { repos: ProjectRepo[]; onChange: (repos: ProjectRepo[]) => void }) {
  const ids = useId();
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [github, setGithub] = useState<{ connected: boolean; repos: GithubRepoChoice[] } | null>(null);
  useEffect(() => {
    let live = true;
    listGithubRepos().then((r) => { if (live) setGithub(r); }).catch(() => { if (live) setGithub({ connected: true, repos: [] }); });
    return () => { live = false; };
  }, []);
  const have = useMemo(() => new Set(repos.map((r) => r.repo.toLowerCase())), [repos]);
  const needle = text.trim().toLowerCase();
  const suggestions = (github?.repos ?? [])
    .filter((r) => !have.has(r.repo.toLowerCase()) && (!needle || r.repo.toLowerCase().includes(needle) || r.description.toLowerCase().includes(needle)))
    .slice(0, SUGGESTIONS);
  const full = repos.length >= MAX_REPOS;

  const add = (choice: string | GithubRepoChoice) => {
    const name = typeof choice === 'string' ? parseRepo(choice) : choice.repo;
    if (!name) { setError(tr('ui.projects.reposBadName')); return; }
    if (have.has(name.toLowerCase())) { setText(''); setError(''); return; }
    if (full) return;
    const picked = typeof choice === 'string' ? (github?.repos ?? []).find((r) => r.repo.toLowerCase() === name.toLowerCase()) : choice;
    onChange([...repos, {
      repo: picked?.repo ?? name, branch: '', default_branch: picked?.default_branch, private: picked?.private, can_push: picked?.can_push,
    }]);
    setText('');
    setError('');
  };
  const setBranch = (repo: string, branch: string) => onChange(repos.map((r) => (r.repo === repo ? { ...r, branch } : r)));
  const remove = (repo: string) => onChange(repos.filter((r) => r.repo !== repo));

  return (
    <div className="space-y-2">
      {repos.length > 0 && (
        <ul className="divide-y divide-line rounded-lg border border-line">
          {repos.map((r) => (
            <li key={r.repo} className="flex flex-wrap items-center gap-2 px-2.5 py-2">
              <FolderGit2 className="h-4 w-4 flex-none text-fg-dim" aria-hidden />
              <a href={`https://github.com/${r.repo}`} target="_blank" rel="noreferrer"
                className="min-w-0 flex-1 truncate font-mono text-[12.5px] text-fg hover:underline">{r.repo}</a>
              {r.private && <Lock className="h-3.5 w-3.5 flex-none text-fg-dim" aria-label={tr('ui.projects.reposPrivate')} />}
              {r.can_push === false && <span className="font-mono text-[10.5px] text-warn-ink">{tr('ui.projects.reposNoPush')}</span>}
              <label className="flex items-center gap-1.5 text-[11.5px] text-fg-dim">
                <span>{tr('ui.projects.reposBase')}</span>
                <Input value={r.branch} onChange={(e) => setBranch(r.repo, e.target.value.trim())}
                  placeholder={r.default_branch || tr('ui.projects.reposDefaultBranch')} aria-label={tr('ui.projects.reposBaseFor', { repo: r.repo })}
                  className="h-8 w-[130px] font-mono text-[12px] md:h-7" />
              </label>
              <button type="button" onClick={() => remove(r.repo)} aria-label={tr('ui.projects.reposRemove', { repo: r.repo })}
                className="grid h-9 w-9 flex-none place-items-center rounded-md text-fg-dim hover:bg-panel-2 hover:text-fg md:h-7 md:w-7">
                <X className="h-3.5 w-3.5" />
              </button>
            </li>
          ))}
        </ul>
      )}
      {!full && (
        <form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); if (text.trim()) add(text); }}>
          <Input id={`${ids}-repo`} value={text} onChange={(e) => { setText(e.target.value); setError(''); }}
            placeholder={tr('ui.projects.reposPlaceholder')} aria-label={tr('ui.projects.reposAdd')} className="h-9 font-mono text-[12.5px] md:h-8" />
          <Button type="submit" size="sm" variant="outline" disabled={!text.trim()}><Plus className="mr-1 h-3.5 w-3.5" />{tr('ui.projects.reposAddButton')}</Button>
        </form>
      )}
      {error && <p role="alert" className="text-[11.5px] text-danger-ink">{error}</p>}
      {!full && suggestions.length > 0 && (
        <div className="flex flex-wrap gap-1.5" aria-label={tr('ui.projects.reposYours')}>
          {suggestions.map((r) => (
            <button key={r.repo} type="button" onClick={() => add(r)} title={r.description || r.repo}
              className={cn('inline-flex min-h-9 max-w-full items-center gap-1.5 rounded-full border border-line px-3 text-[12px] text-fg-dim transition hover:border-fg-dim hover:text-fg md:min-h-7')}>
              <Plus className="h-3 w-3 flex-none" aria-hidden />
              <span className="truncate font-mono">{r.repo}</span>
              {r.private && <Lock className="h-3 w-3 flex-none" aria-hidden />}
            </button>
          ))}
        </div>
      )}
      {github && !github.connected && (
        <p className="text-[11.5px] leading-relaxed text-fg-dim">
          {tr('ui.projects.reposNotConnected')}{' '}
          <Link to="/settings/apps" className="text-accent-ink hover:underline">{tr('ui.projects.reposConnect')}</Link>
        </p>
      )}
    </div>
  );
}
