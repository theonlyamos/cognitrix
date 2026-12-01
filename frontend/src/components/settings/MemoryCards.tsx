import { useEffect, useState } from 'react';
import { api, errorMessage } from '@/lib/api';
import { cn } from '@/lib/utils';
import { SubHeading, buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';

interface Card { id: string; kind: 'person' | 'project'; name: string; aliases: string[]; summary: string; locked: boolean }

const field = 'w-full rounded-lg border border-line bg-bg px-2.5 text-[13px] text-fg placeholder:text-fg-dim focus:border-accent';

function CardForm({ initial, busy, onSave, onCancel }: {
  initial?: Card; busy: boolean; onCancel: () => void;
  onSave: (card: { kind: string; name: string; summary: string; aliases: string[] }) => void;
}) {
  const [kind, setKind] = useState<string>(initial?.kind ?? 'person');
  const [name, setName] = useState(initial?.name ?? '');
  const [aliases, setAliases] = useState((initial?.aliases ?? []).join(', '));
  const [summary, setSummary] = useState(initial?.summary ?? '');
  return (
    <form className="flex flex-col gap-2.5 rounded-[10px] border border-line bg-panel p-3"
      onSubmit={(e) => { e.preventDefault(); onSave({ kind, name, summary, aliases: aliases.split(',').map((a) => a.trim()).filter(Boolean) }); }}>
      <div className="flex flex-wrap gap-2">
        <select value={kind} onChange={(e) => setKind(e.target.value)} aria-label="Card is about" className={cn(field, 'h-9 w-auto')}>
          <option value="person">Person</option>
          <option value="project">Project</option>
        </select>
        <input value={name} onChange={(e) => setName(e.target.value)} required maxLength={80} placeholder="Name" aria-label="Name" className={cn(field, 'h-9 min-w-[160px] flex-1')} />
        <input value={aliases} onChange={(e) => setAliases(e.target.value)} placeholder="Other names, separated by commas" aria-label="Other names" className={cn(field, 'h-9 min-w-[200px] flex-1')} />
      </div>
      <textarea value={summary} onChange={(e) => setSummary(e.target.value)} required rows={4} maxLength={900}
        placeholder="What your agents should know about them" aria-label="What is known" className={cn(field, 'resize-y py-2 leading-relaxed')} />
      <div className="flex gap-2">
        <button type="submit" disabled={busy || !name.trim() || !summary.trim()} className={primaryButtonClass}>Save card</button>
        <button type="button" onClick={onCancel} className={buttonClass}>Cancel</button>
      </div>
    </form>
  );
}

/** Settings › Memory: one card per person and project, built from the saved memories. */
export function MemoryCards({ reloadKey }: { reloadKey: number }) {
  const [cards, setCards] = useState<Card[] | null>(null);
  const [editing, setEditing] = useState<string | 'new' | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState<string | null>(null);

  const load = () => api.get<{ cards: Card[] }>('/memories/cards').then((r) => setCards(r.data.cards || [])).catch(() => setCards([]));
  useEffect(() => { void load(); }, [reloadKey]);

  const run = async (name: string, call: () => Promise<unknown>, fallback: string) => {
    setBusy(name);
    setError(null);
    try {
      await call();
      await load();
      return true;
    } catch (e) {
      setError(errorMessage(e, fallback));
      return false;
    } finally {
      setBusy('');
    }
  };

  if (cards === null) return null;
  return (
    <section>
      <SubHeading className="!mt-6">People and projects ({cards.length})</SubHeading>
      <p className="mb-2.5 max-w-[68ch] text-[12.5px] leading-relaxed text-fg-dim">
        One card for each person and project your memories mention more than once. When you name one in a chat, your agent reads its whole card. Cards are rewritten after each tidy; a card you edit stays as you wrote it.
      </p>
      <div className="mb-2.5 flex flex-wrap gap-2">
        <button type="button" disabled={!!busy} className={buttonClass}
          onClick={() => void run('refresh', () => api.post('/memories/cards/refresh'), 'Could not refresh the cards.')}>
          {busy === 'refresh' ? 'Writing cards' : 'Refresh cards'}
        </button>
        <button type="button" className={buttonClass} onClick={() => { setError(null); setEditing('new'); }}>Add a card</button>
      </div>
      {error && <p role="alert" className="mb-2 text-[12.5px] text-danger-ink">{error}</p>}
      {editing === 'new' && (
        <CardForm busy={!!busy} onCancel={() => setEditing(null)}
          onSave={(card) => void run('save', () => api.post('/memories/cards', card), 'Could not save the card.').then((ok) => { if (ok) setEditing(null); })} />
      )}
      {cards.length > 0 && (
        <ul className="mt-2 grid gap-2 md:grid-cols-2">
          {cards.map((card) => (editing === card.id ? (
            <li key={card.id} className="md:col-span-2">
              <CardForm initial={card} busy={!!busy} onCancel={() => setEditing(null)}
                onSave={(next) => void run('save', () => api.put(`/memories/cards/${card.id}`, { ...next, locked: true }), 'Could not save the card.').then((ok) => { if (ok) setEditing(null); })} />
            </li>
          ) : (
            <li key={card.id} className="rounded-[10px] border border-line bg-panel px-3.5 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[14px] font-semibold">{card.name}</span>
                <span className="rounded bg-panel-2 px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-[0.06em] text-fg-dim">
                  {card.kind === 'person' ? 'Person' : 'Project'}
                </span>
                {card.locked && <span className="font-mono text-[10px] uppercase tracking-[0.06em] text-accent-ink">Edited by you</span>}
              </div>
              {card.aliases.length > 0 && <div className="mt-0.5 text-[11.5px] text-fg-dim">Also: {card.aliases.join(', ')}</div>}
              <p className="mt-1.5 whitespace-pre-wrap text-[13px] leading-relaxed">{card.summary}</p>
              <div className="mt-1.5 flex gap-0.5">
                <button type="button" className={quietButtonClass} onClick={() => { setError(null); setEditing(card.id); }}>Edit</button>
                {card.locked && (
                  <button type="button" disabled={!!busy} className={quietButtonClass} title="Let the next tidy rewrite this card from your memories"
                    onClick={() => void run('unlock', () => api.put(`/memories/cards/${card.id}`, { ...card, locked: false }), 'Could not change the card.')}>
                    Let tidy rewrite it
                  </button>
                )}
                <button type="button" disabled={!!busy} className={cn(quietButtonClass, 'hover:text-danger-ink')}
                  onClick={() => void run('delete', () => api.delete(`/memories/cards/${card.id}`), 'Could not remove the card.')}>
                  Remove
                </button>
              </div>
            </li>
          )))}
        </ul>
      )}
    </section>
  );
}
