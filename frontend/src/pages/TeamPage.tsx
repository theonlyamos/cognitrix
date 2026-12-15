import { useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { useResource } from '@/hooks/useResource';
import { Input } from '@/lib/components/ui/input';
import { Textarea } from '@/lib/components/ui/textarea';
import { Select } from '@/lib/components/ui/select';
import { LoadingState } from '@/components/list-ui';
import { Field, PageForm, CheckList } from '@/components/form';
import { tr } from '@/lib/i18n';
import { LIGHT } from '@/lib/sharedGet';

interface Agent { id: string; name: string; llm?: { provider?: string; model?: string } }
interface TeamData {
  id?: string;
  name?: string;
  description?: string;
  assigned_agents?: string[];
  leader_id?: string | null;
  share_lessons?: boolean | null;
}

export default function TeamPage() {
  const { teamId } = useParams();
  const navigate = useNavigate();
  const editing = Boolean(teamId);
  const backTo = editing ? `/teams/${teamId}` : '/agents?tab=teams';

  const { data: existing, loading: loadingTeam } = useResource<TeamData>(teamId ? `/teams/${teamId}` : null);
  const { data: agentList } = useResource<Agent[]>('/agents', LIGHT);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [assigned, setAssigned] = useState<Set<string>>(new Set());
  const [leader, setLeader] = useState('');
  const [shareLessons, setShareLessons] = useState(true);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!existing) return;
    setName(existing.name || '');
    setDescription(existing.description || '');
    setAssigned(new Set(existing.assigned_agents || []));
    setLeader(existing.leader_id || '');
    setShareLessons(existing.share_lessons !== false);
  }, [existing]);

  const agents = useMemo(() => (agentList || []).filter((a) => a.id), [agentList]);
  const assignedAgents = useMemo(() => agents.filter((a) => assigned.has(a.id)), [agents, assigned]);

  const toggleAgent = (id: string) =>
    setAssigned((s) => {
      const n = new Set(s);
      if (n.has(id)) {
        n.delete(id);
        if (leader === id) setLeader('');
      } else n.add(id);
      return n;
    });

  const save = async () => {
    if (!name.trim()) return setError(tr('ui.teamPage.giveTheTeamAName'));
    if (!description.trim()) return setError(tr('ui.teamPage.describeTheTeam'));
    setError('');
    setSaving(true);
    try {
      const response = await api.post('/teams', {
        ...(teamId ? { id: teamId } : {}),
        name: name.trim(),
        description: description.trim(),
        assigned_agents: [...assigned],
        leader_id: leader || null,
        share_lessons: shareLessons,
      });
      const id = teamId || response.data?.id;
      navigate(id ? `/teams/${id}` : '/teams');
    } catch (e) {
      setError(errorMessage(e, tr('ui.teamPage.couldNotSaveTheTeam')));
    } finally {
      setSaving(false);
    }
  };

  if (editing && loadingTeam) {
    return <div className="flex-1 flex flex-col h-full min-w-0 bg-bg"><LoadingState label={tr('ui.teamPage.loadingTeam')} /></div>;
  }

  return (
    <PageForm
      eyebrow={editing ? 'EDIT TEAM' : 'NEW TEAM'}
      trail={editing
        ? [{ label: tr('ui.teamPage.teams'), to: '/agents?tab=teams' }, { label: name || tr('ui.teamPage.editTeam'), to: backTo }]
        : [{ label: tr('ui.teamPage.teams'), to: '/agents?tab=teams' }]}
      title={editing ? tr('ui.teamPage.editTeam') : tr('ui.teamPage.newTeam')}
      backTo={backTo}
      error={error}
      onSave={save}
      saving={saving}
    >
      <Field label={tr('ui.teamPage.name')} required>
        <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={tr('ui.teamPage.researchSquad')} autoFocus />
      </Field>

      <Field label={tr('ui.teamPage.description')} required>
        <Textarea rows={3} value={description} onChange={(e) => setDescription(e.target.value)} placeholder={tr('ui.teamPage.whatDoesThisTeamDo')} />
      </Field>

      <Field label={tr('ui.teamPage.membersSize', { size: assigned.size })} composite>
        <CheckList
          options={agents.map((a) => ({ value: a.id, label: a.name, sub: `${a.llm?.provider || '—'} · ${a.llm?.model || '—'}` }))}
          selected={assigned}
          onToggle={toggleAgent}
          empty={tr('ui.teamPage.noAgentsCreateOneFirst')}
        />
      </Field>

      <Field label={tr('ui.teamPage.leader')} hint={tr('ui.teamPage.mustBeAMember')}>
        <Select value={leader} onChange={(e) => setLeader(e.target.value)} disabled={assignedAgents.length === 0}>
          <option value="">{tr('ui.teamPage.none')}</option>
          {assignedAgents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </Select>
      </Field>

      <label className="flex items-start gap-2.5 text-[13px]">
        <input type="checkbox" className="mt-0.5" checked={shareLessons} onChange={(e) => setShareLessons(e.target.checked)} />
        <span>
          {tr('ui.teamPage.shareLessonsInThisTeam')}
          <span className="mt-0.5 block text-[12px] text-fg-dim">{tr('ui.teamPage.whatOneAgentLearnsFrom')}</span>
        </span>
      </label>
    </PageForm>
  );
}
