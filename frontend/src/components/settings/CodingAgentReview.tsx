import { useEffect, useMemo, useState } from 'react';
import type { CodingAgentSources } from '@/lib/memories';
import { buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';
import { tr, trn } from '@/lib/i18n';

type Mode = 'model' | 'local';

export interface CodingAgentPick {
  files: { computer: string; paths: string[] }[];
  mode: Mode;
  reader?: string;
}

const fileKey = (computer: string, path: string) => `${computer}\u0000${path}`;
const DEFAULT_LIMITS = { file: 12_000, harness: 20_000, total: 60_000 };

/** Before anything is opened or sent: every file found on each computer (all ticked, listed from
 *  file metadata), how much of the ticked ones will be read, and where the text goes: the named
 *  model and every address on its way, or "on this device" line by line. */
export function CodingAgentReview({ sources, busy, onImport, onCancel }: {
  sources: CodingAgentSources;
  busy: boolean;
  onImport: (pick: CodingAgentPick) => void;
  onCancel: () => void;
}) {
  const all = useMemo(() => sources.computers.flatMap((c) => (c.found ?? []).flatMap((h) => h.files
    .filter((f) => !f.shared).map((f) => ({ computer: c.id, harness: h.harness, path: f.path, bytes: f.bytes, pc: !!c.pc })))), [sources]);
  const [picked, setPicked] = useState<Set<string>>(() => new Set(all.map((f) => fileKey(f.computer, f.path))));
  const reader = sources.reader;
  const [mode, setMode] = useState<Mode>(reader ? 'model' : 'local');
  // A refreshed preview with no model left: only "on this device" can be sent.
  useEffect(() => { if (!reader) setMode('local'); }, [reader]);
  const chosen = all.filter((f) => picked.has(fileKey(f.computer, f.path)));

  // What will actually be read of the ticked files, by the same limits the server uses.
  const limits = sources.limits ?? DEFAULT_LIMITS;
  const estimate = useMemo(() => {
    let total = 0;
    let cut = false;
    for (const computer of new Set(chosen.map((f) => f.computer))) {
      let onComputer = 0;
      for (const harness of new Set(chosen.filter((f) => f.computer === computer).map((f) => f.harness))) {
        let onHarness = 0;
        for (const f of chosen.filter((x) => x.computer === computer && x.harness === harness)) {
          const room = Math.min(limits.harness - onHarness, limits.total - onComputer);
          const take = Math.max(0, Math.min(f.bytes, limits.file, room));
          if (take < f.bytes) cut = true;
          onHarness += take;
          onComputer += take;
        }
      }
      total += onComputer;
    }
    return { total, cut };
  }, [chosen, limits]);
  const fromPc = chosen.some((f) => f.pc) && !sources.server_on_device;

  const toggle = (key: string) => setPicked((old) => {
    const next = new Set(old);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });
  const effectiveMode: Mode = reader ? mode : 'local';
  const submit = () => {
    const byComputer = new Map<string, string[]>();
    for (const f of chosen) byComputer.set(f.computer, [...(byComputer.get(f.computer) ?? []), f.path]);
    onImport({
      files: [...byComputer].map(([computer, paths]) => ({ computer, paths })),
      mode: effectiveMode,
      ...(effectiveMode === 'model' && reader ? { reader: reader.key } : {}),
    });
  };
  const sends = effectiveMode === 'model' && reader && !reader.on_device;
  const routeText = reader ? reader.route.map((r) => (r.name === r.host ? r.host : `${r.name} (${r.host})`)).join(' → ') : '';

  return (
    <section className="space-y-3 rounded-[10px] border border-line bg-bg p-3" aria-label={tr('ui.settings.memory.importFromCodingAgents')}>
      <p className="text-[12.5px] leading-relaxed text-fg-dim">{tr('ui.settings.memory.codingAgentReviewIntro')}</p>

      {all.length === 0 && <p className="text-[13px] text-fg-dim">{tr('ui.settings.memory.noCodingAgentFiles')}</p>}
      {sources.computers.map((c) => (
        <div key={c.id || c.where} className="space-y-1.5">
          <p className="text-[12.5px] font-medium">{c.where}</p>
          {c.error ? (
            <p className="text-[12px] text-fg-dim">{tr('ui.settings.memory.couldNotReadWhere', { where: c.where, reason: c.error })}</p>
          ) : (c.found ?? []).filter((h) => h.files.some((f) => !f.shared)).map((h) => (
            <fieldset key={h.harness} className="space-y-1 pl-1">
              <legend className="text-[11.5px] text-fg-dim">{h.label}</legend>
              {h.files.filter((f) => !f.shared).map((f) => {
                const key = fileKey(c.id, f.path);
                return (
                  <label key={key} className="flex items-center gap-2 text-[12.5px]">
                    <input type="checkbox" checked={picked.has(key)} disabled={busy} onChange={() => toggle(key)} className="accent-[var(--accent)]" />
                    <span className="min-w-0 flex-1 truncate font-mono text-[11.5px]">{f.path}</span>
                    <span className="text-[11px] text-fg-dim">{tr('ui.settings.memory.fileSizeKb', { size: Math.max(1, Math.round(f.bytes / 1024)).toLocaleString() })}</span>
                  </label>
                );
              })}
            </fieldset>
          ))}
        </div>
      ))}

      <fieldset className="space-y-1.5 border-t border-line pt-2.5" disabled={busy}>
        <legend className="mb-1 text-[12.5px] font-medium">{tr('ui.settings.memory.whoReadsThem')}</legend>
        {reader && (
          <label className="flex items-start gap-2 text-[12.5px]">
            <input type="radio" name="coding-agent-reader" checked={effectiveMode === 'model'} onChange={() => setMode('model')} className="mt-[3px]" />
            <span>
              {tr('ui.settings.memory.readWithModel', { model: reader.model, provider: reader.provider_label })}
              <span className="block text-[11.5px] text-fg-dim">
                {reader.on_device
                  ? tr('ui.settings.memory.modelRunsOnThisComputer')
                  : tr('ui.settings.memory.textIsSentTo', { route: routeText })}
              </span>
            </span>
          </label>
        )}
        <label className="flex items-start gap-2 text-[12.5px]">
          <input type="radio" name="coding-agent-reader" checked={effectiveMode === 'local'} onChange={() => setMode('local')} className="mt-[3px]" />
          <span>
            {tr('ui.settings.memory.readOnThisDeviceOnly')}
            <span className="block text-[11.5px] text-fg-dim">{tr('ui.settings.memory.eachLineBecomesASuggestion')}</span>
          </span>
        </label>
        {fromPc && <p className="text-[11.5px] text-fg-dim">{tr('ui.settings.memory.pcTextGoesToServer')}</p>}
      </fieldset>

      <div className="flex flex-wrap items-center gap-2">
        <span className="flex-1 text-[11.5px] text-fg-dim">
          {trn(chosen.length, 'ui.settings.memory.filesPicked_one', 'ui.settings.memory.filesPicked_other', { chars: estimate.total.toLocaleString() })}
          {estimate.cut && ` ${tr('ui.settings.memory.longFilesAreCut')}`}
        </span>
        {/* The import can't be stopped once sent, so Cancel only works before it. */}
        <button type="button" onClick={onCancel} disabled={busy} className={quietButtonClass}>{tr('ui.settings.memory.cancel')}</button>
        <button type="button" disabled={busy || chosen.length === 0} onClick={submit} className={sends ? primaryButtonClass : buttonClass}>
          {busy ? tr('ui.settings.memory.reading')
            : sends ? trn(chosen.length, 'ui.settings.memory.sendFilesToProvider_one', 'ui.settings.memory.sendFilesToProvider_other', { provider: reader.provider_label })
              : trn(chosen.length, 'ui.settings.memory.importFiles_one', 'ui.settings.memory.importFiles_other')}
        </button>
      </div>
    </section>
  );
}
