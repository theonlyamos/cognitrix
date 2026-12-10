import { useEffect, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { FolderOpen } from 'lucide-react';
import { errorMessage } from '@/lib/api';
import { arenaApi, defaultContenders, type ArenaKind, type ArenaOptions, type ContenderPick } from '@/lib/arena';
import { isDesktop } from '@/lib/desktop';
import { pickFolder, recentFolders } from '@/lib/folders';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Textarea } from '@/lib/components/ui/textarea';
import ContenderPicker from '@/components/arena/ContenderPicker';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface MatchPrefill {
  prompt?: string;
  kind?: ArenaKind;
  contenders?: ContenderPick[];
  folder?: string;
  test_command?: string;
  category?: string;
  blind?: boolean;
  judge?: boolean;
}

function categoryLabel(c: string): string {
  switch (c) {
    case 'code': return tr('ui.arena.common.code');
    case 'writing': return tr('ui.arena.common.writing');
    case 'research': return tr('ui.arena.common.research');
    default: return tr('ui.arena.common.general');
  }
}

/** Start a match: what to ask, who answers, and how it is judged. */
export default function NewMatchForm({ options, prefill, onCancel }: {
  options: ArenaOptions;
  prefill?: MatchPrefill | null;
  onCancel: () => void;
}) {
  const navigate = useNavigate();
  const [kind, setKind] = useState<ArenaKind>(prefill?.kind ?? 'chat');
  const [prompt, setPrompt] = useState(prefill?.prompt ?? '');
  const [contenders, setContenders] = useState<ContenderPick[]>(prefill?.contenders ?? defaultContenders(options));
  const [blind, setBlind] = useState(prefill?.blind ?? true);
  const [judge, setJudge] = useState(prefill?.judge ?? false);
  const [category, setCategory] = useState(prefill?.category ?? '');
  const [folder, setFolder] = useState(prefill?.folder ?? recentFolders()[0] ?? '');
  const [testCommand, setTestCommand] = useState(prefill?.test_command ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  // A code match is judged by its tests first, then the Reviewer.
  useEffect(() => {
    if (kind === 'code') setJudge(true);
  }, [kind]);

  const browse = async () => {
    const picked = await pickFolder();
    if (picked) setFolder(picked);
  };

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!prompt.trim()) {
      setError(tr('ui.arena.newMatchForm.writeWhatTheContendersShould'));
      return;
    }
    if (kind === 'code' && !folder.trim()) {
      setError(tr('ui.arena.newMatchForm.pickTheProjectFolderFor'));
      return;
    }
    setBusy(true);
    setError('');
    try {
      const match = await arenaApi.start({
        prompt: prompt.trim(),
        contenders,
        kind,
        blind,
        judge: judge ? 'ai' : 'off',
        category: category || (kind === 'code' ? 'code' : ''),
        folder: kind === 'code' ? folder.trim() : '',
        test_command: kind === 'code' ? testCommand.trim() : '',
      });
      navigate(`/arena/${match.id}`);
    } catch (err) {
      setError(errorMessage(err, tr('ui.arena.newMatchForm.couldNotStartTheMatch')));
      setBusy(false);
    }
  };

  const segment = (value: ArenaKind, label: string) => (
    <button
      type="button"
      role="radio"
      aria-checked={kind === value}
      onClick={() => setKind(value)}
      className={cn(
        'min-h-9 flex-1 rounded-md px-3 text-[13px] transition-colors md:min-h-8',
        kind === value ? 'bg-bg font-medium text-fg shadow-sm' : 'text-fg-dim hover:text-fg',
      )}
    >
      {label}
    </button>
  );

  return (
    <form onSubmit={submit} className="space-y-4 rounded-[10px] border border-line bg-panel p-4 md:p-5" aria-label={tr('ui.arena.newMatchForm.newMatch')}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-[15px] font-semibold">{tr('ui.arena.newMatchForm.newMatch')}</h2>
        <div role="radiogroup" aria-label={tr('ui.arena.newMatchForm.kindOfMatch')} className="flex w-full gap-1 rounded-lg bg-panel-2 p-1 sm:w-64">
          {segment('chat', tr('ui.arena.common.answers'))}
          {segment('code', tr('ui.arena.common.code'))}
        </div>
      </div>

      <label className="block space-y-1.5">
        <span className="text-[13px] font-medium">{kind === 'code' ? tr('ui.arena.newMatchForm.whatShouldEachContenderBuild') : tr('ui.arena.newMatchForm.whatShouldTheyAnswer')}</span>
        <Textarea
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          rows={4}
          placeholder={kind === 'code' ? tr('ui.arena.newMatchForm.addARetryWithBackoff') : tr('ui.arena.newMatchForm.explainTheDifferenceBetweenA')}
        />
      </label>

      <div className="space-y-1.5">
        <span className="text-[13px] font-medium">{tr('ui.arena.newMatchForm.contenders')}</span>
        <ContenderPicker options={options} value={contenders} onChange={setContenders} />
      </div>

      {kind === 'code' && (
        <div className="grid gap-3 md:grid-cols-2">
          <label className="block space-y-1.5">
            <span className="text-[13px] font-medium">{tr('ui.arena.newMatchForm.projectFolderAGitRepository')}</span>
            <div className="flex gap-2">
              <Input value={folder} onChange={(e) => setFolder(e.target.value)} placeholder="/home/me/code/my-app" className="min-w-0 flex-1" />
              {isDesktop() && (
                <Button type="button" variant="outline" size="icon" onClick={browse} aria-label={tr('ui.arena.newMatchForm.chooseFolder')}>
                  <FolderOpen size={16} aria-hidden />
                </Button>
              )}
            </div>
            <span className="block text-[12px] text-fg-dim">{tr('ui.arena.newMatchForm.eachContenderWorksInIts')}</span>
          </label>
          <label className="block space-y-1.5">
            <span className="text-[13px] font-medium">{tr('ui.arena.newMatchForm.testCommandOptional')}</span>
            <Input value={testCommand} onChange={(e) => setTestCommand(e.target.value)} placeholder="pytest -q" />
            <span className="block text-[12px] text-fg-dim">
              {options.commands ? tr('ui.arena.newMatchForm.runsOnThisComputerInEachCopy') : tr('ui.arena.newMatchForm.testsOnlyRunInThe')}
            </span>
          </label>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-[13.5px]">
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={blind} onChange={(e) => setBlind(e.target.checked)} className="h-4 w-4 accent-[rgb(var(--accent-rgb))]" />
          {tr('ui.arena.newMatchForm.blindNamesHiddenUntilYou')}
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={judge} onChange={(e) => setJudge(e.target.checked)} className="h-4 w-4 accent-[rgb(var(--accent-rgb))]" />
          {kind === 'code' ? tr('ui.arena.newMatchForm.judgeTestsThenReviewerAgent') : tr('ui.arena.newMatchForm.aiJudge')}
        </label>
        <label className="flex items-center gap-2">
          <span className="text-fg-dim">{tr('ui.arena.newMatchForm.category')}</span>
          <Select value={category} onChange={(e) => setCategory(e.target.value)} className="h-9 w-36 md:h-8">
            <option value="">{kind === 'code' ? tr('ui.arena.newMatchForm.code') : tr('ui.arena.newMatchForm.general')}</option>
            {options.categories.filter((c) => c !== 'general').map((c) => (
              <option key={c} value={c}>{categoryLabel(c)}</option>
            ))}
          </Select>
        </label>
      </div>

      {error && <p role="alert" className="text-[13px] text-danger-ink">{error}</p>}

      <div className="flex justify-end gap-2">
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>{tr('ui.arena.newMatchForm.cancel')}</Button>
        <Button type="submit" size="sm" disabled={busy}>{busy ? tr('ui.arena.newMatchForm.starting') : tr('ui.arena.newMatchForm.startMatch')}</Button>
      </div>
    </form>
  );
}
