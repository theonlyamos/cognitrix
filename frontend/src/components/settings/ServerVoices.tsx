import { type ReactNode, useCallback, useEffect, useState } from 'react';
import { api, errorMessage } from '@/lib/api';
import { notifySpeechOptionsChanged } from '@/lib/speech';
import { Group, SettingRow, buttonClass, quietButtonClass } from './ui';
import { tr } from '@/lib/i18n';

interface ServerVoice {
  id: string;
  title: string;
  state: string;
  owner: string;
  owner_name: string;
}

interface Person {
  id: string;
  name: string;
  email: string;
}

/** Settings › Voice, for admins: the private voices on the server's Fish
 *  account. A voice nobody here owns (made before owners were recorded, a
 *  removed person's, or one whose save failed) can be given to its owner or
 *  deleted. */
export function ServerVoicesSettings({ heading }: { heading?: ReactNode }) {
  const [voices, setVoices] = useState<ServerVoice[] | null>(null);
  const [people, setPeople] = useState<Person[]>([]);
  const [giving, setGiving] = useState<Record<string, string>>({});
  const [confirming, setConfirming] = useState('');
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    try {
      const [list, users] = await Promise.all([
        api.get<{ voices: ServerVoice[] }>('/audio/fish/server-voices'),
        api.get<{ users: Person[] }>('/admin/users'),
      ]);
      setVoices(list.data.voices);
      setPeople(users.data.users ?? []);
    } catch {
      setVoices(null);  // no server key, or not an admin: nothing to show
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const give = async (voice: ServerVoice) => {
    const userId = giving[voice.id];
    if (!userId) return;
    setBusy(voice.id);
    setError('');
    try {
      await api.put(`/audio/fish/server-voices/${voice.id}/owner`, { user_id: userId });
      await load();
      notifySpeechOptionsChanged();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.serverVoices.couldNotGiveTheVoice')));
    } finally {
      setBusy('');
    }
  };

  const remove = async (voice: ServerVoice) => {
    setBusy(voice.id);
    setError('');
    try {
      await api.delete(`/audio/fish/server-voices/${voice.id}`);
      setConfirming('');
      await load();
      notifySpeechOptionsChanged();
    } catch (err) {
      setError(errorMessage(err, tr('ui.settings.serverVoices.couldNotDeleteTheVoice')));
    } finally {
      setBusy('');
    }
  };

  if (!voices || !voices.length) return null;
  return (
    <>
      {heading}
      <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.settings.serverVoices.privateVoicesOnTheServer')}</p>
      <Group>
        {voices.map((voice) => (
          <SettingRow key={voice.id} label={voice.title}
            detail={voice.owner ? tr('ui.settings.serverVoices.belongsTo', { name: voice.owner_name || voice.owner })
              : tr('ui.settings.serverVoices.nobodyHereOwnsIt')}>
            {!voice.owner && (
              <>
                <select aria-label={tr('ui.settings.serverVoices.whoseVoiceIsIt')} className="h-8 rounded-lg border border-line bg-panel px-2 text-[12.5px]"
                  value={giving[voice.id] ?? ''} onChange={(e) => setGiving((g) => ({ ...g, [voice.id]: e.target.value }))}>
                  <option value="">{tr('ui.settings.serverVoices.whoseVoiceIsIt')}</option>
                  {people.map((p) => <option key={p.id} value={p.id}>{p.name || p.email}</option>)}
                </select>
                <button type="button" className={buttonClass} disabled={!giving[voice.id] || busy === voice.id}
                  onClick={() => void give(voice)}>{tr('ui.settings.serverVoices.give')}</button>
              </>
            )}
            {confirming === voice.id ? (
              <>
                <button type="button" className={buttonClass} disabled={busy === voice.id} onClick={() => void remove(voice)}>
                  {tr('ui.settings.ownVoice.deleteForGood')}
                </button>
                <button type="button" className={quietButtonClass} onClick={() => setConfirming('')}>{tr('ui.settings.ownVoice.keep')}</button>
              </>
            ) : (
              <button type="button" className={quietButtonClass} onClick={() => setConfirming(voice.id)}>{tr('ui.settings.ownVoice.delete')}</button>
            )}
          </SettingRow>
        ))}
      </Group>
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
    </>
  );
}
