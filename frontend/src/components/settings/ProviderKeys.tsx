import { useEffect, useState } from 'react';
import { errorMessage } from '@/lib/api';
import { Input } from '@/lib/components/ui/input';
import { Textarea } from '@/lib/components/ui/textarea';
import { KEY_URLS, PROVIDER_LABELS } from '@/lib/providers';
import ProviderIcon, { hasProviderIcon } from '@/components/ProviderIcon';
import { clearModelCache } from '@/lib/liveModels';
import { notifyVoiceSettingsChanged } from '@/lib/voice';
import {
  keepProviderKeyHere, listProviderKeys, removeProviderKey, saveProviderKey, testProviderKey,
  type ProviderKey, type ProviderKeyList,
} from '@/lib/providerKeys';
import { Group, SettingRow, StatusPill, buttonClass, primaryButtonClass, quietButtonClass } from './ui';
import { tr } from '@/lib/i18n';

const SHORT: Record<string, string> = {
  openrouter: 'OR', openai: 'AI', anthropic: 'A\\', google: 'G', vertex: 'VX', bedrock: 'AWS', groq: 'GQ', cerebras: 'CB', ollama: 'OL',
};

type Result = { ok: boolean; message: string };

function Status({ row }: { row: ProviderKey }) {
  switch (row.source) {
    case 'saved': return <StatusPill tone="ok">{tr('ui.settings.providerKeys.saved')}</StatusPill>;
    case 'local': return <StatusPill tone="off">{tr('ui.settings.providerKeys.noKeyNeeded')}</StatusPill>;
    default: return <StatusPill tone="off">{tr('ui.settings.providerKeys.notSet')}</StatusPill>;
  }
}

function ProviderRow({ row, canEdit, shared, onChange }: {
  row: ProviderKey; canEdit: boolean; shared: boolean; onChange: (next: ProviderKey) => void;
}) {
  const label = PROVIDER_LABELS[row.id] ?? row.id;
  // Google Vertex AI: a service-account key file (JSON), kept on this device.
  const keyFile = row.kind === 'service_account';
  const [adding, setAdding] = useState(false);
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState<'save' | 'test' | 'remove' | 'here' | null>(null);
  const [result, setResult] = useState<Result | null>(null);

  const test = async () => {
    setBusy('test');
    setResult(null);
    try {
      setResult(await testProviderKey(row.id));
    } catch (e) {
      setResult({ ok: false, message: errorMessage(e, tr('ui.settings.providerKeys.couldNotRunTheTest')) });
    } finally {
      setBusy(null);
    }
  };

  const save = async () => {
    setBusy('save');
    setResult(null);
    try {
      onChange(await saveProviderKey(row.id, key.trim()));
      clearModelCache(); // the new key may see other models
      notifyVoiceSettingsChanged(); // ...and may change the speech-to-text provider
      setKey('');
      setAdding(false);
      setBusy('test');
      setResult(await testProviderKey(row.id));
    } catch (e) {
      setResult({ ok: false, message: errorMessage(e, tr('ui.settings.providerKeys.couldNotSaveTheKey')) });
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    setBusy('remove');
    setResult(null);
    try {
      onChange(await removeProviderKey(row.id));
      notifyVoiceSettingsChanged();
      clearModelCache();
    } catch (e) {
      setResult({ ok: false, message: errorMessage(e, tr('ui.settings.providerKeys.couldNotRemoveTheKey')) });
    } finally {
      setBusy(null);
    }
  };

  const readKeyFile = async (file: File | undefined) => {
    if (!file) return;
    try {
      setKey(await file.text());
    } catch (e) {
      setResult({ ok: false, message: errorMessage(e, tr('ui.settings.providerKeys.couldNotReadThatFile')) });
    }
  };

  const keepHere = async (on: boolean) => {
    setBusy('here');
    setResult(null);
    try {
      onChange(await keepProviderKeyHere(row.id, on));
      notifyVoiceSettingsChanged();
    } catch (e) {
      setResult({ ok: false, message: errorMessage(e, tr('ui.settings.providerKeys.couldNotSaveTheKey')) });
    } finally {
      setBusy(null);
    }
  };

  const detail = (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <Status row={row} />
      {row.source === 'saved' && row.hint && <span className="font-mono text-[11.5px]">{row.hint}</span>}
      {keyFile && row.source === 'saved' && row.project && (
        <span className="font-mono text-[11.5px]">{row.project} · {row.location}</span>
      )}
      {keyFile ? (
        <span className="text-[11.5px] text-fg-dim">{tr('ui.settings.providerKeys.onThisDeviceOnly')}</span>
      ) : row.device_only ? (
        <span className="text-[11.5px] text-fg-dim">{tr('ui.settings.providerKeys.onThisDeviceOnly')}</span>
      ) : shared && row.source === 'saved' ? (
        <span className="text-[11.5px] text-fg-dim">{tr('ui.settings.providerKeys.sharedWithYourDevices')}</span>
      ) : null}
      {row.source === 'local' && <span className="font-mono text-[11.5px]">{row.base_url.replace(/^https?:\/\//, '').replace(/\/v1\/?$/, '')}</span>}
    </span>
  );

  const editable = canEdit && row.source !== 'local';

  return (
    <div>
      <SettingRow
        label={label}
        detail={detail}
        lead={hasProviderIcon(row.id)
          ? <span aria-hidden="true" className="grid h-7 w-7 flex-none place-items-center rounded-[7px] bg-panel-2"><ProviderIcon provider={row.id} size={16} /></span>
          : <span aria-hidden="true" className="grid h-7 w-7 flex-none place-items-center rounded-[7px] bg-panel-2 font-mono text-[11px] font-medium">{SHORT[row.id] ?? row.id[0].toUpperCase()}</span>}
      >
        {row.source !== 'none' && (
          <button type="button" onClick={test} disabled={!!busy} className={quietButtonClass}>
            {busy === 'test' ? tr('ui.settings.providerKeys.testing') : row.source === 'local' ? tr('ui.settings.providerKeys.check') : tr('ui.settings.providerKeys.test')}
          </button>
        )}
        {/* Before a key is saved and before pairing too, so a key meant to
            stay here never goes out first. */}
        {editable && row.source !== 'local' && !adding && !keyFile && (
          <button type="button" onClick={() => void keepHere(!row.device_only)} disabled={!!busy} className={quietButtonClass}
            title={tr('ui.settings.providerKeys.keepHereTitle')}>
            {row.device_only ? tr('ui.settings.providerKeys.shareWithMyDevices') : tr('ui.settings.providerKeys.keepOnThisDevice')}
          </button>
        )}
        {editable && row.source === 'saved' && !adding && (
          <>
            <button type="button" onClick={() => setAdding(true)} disabled={!!busy} className={quietButtonClass}>{tr('ui.settings.providerKeys.replace')}</button>
            <button type="button" onClick={remove} disabled={!!busy} className={quietButtonClass}>
              {busy === 'remove' ? tr('ui.settings.providerKeys.removing') : tr('ui.settings.providerKeys.remove')}
            </button>
          </>
        )}
        {editable && row.source === 'none' && !adding && (
          <button type="button" onClick={() => setAdding(true)} className={buttonClass}>
            {keyFile ? tr('ui.settings.providerKeys.addKeyFile') : tr('ui.settings.providerKeys.addKey')}
          </button>
        )}
      </SettingRow>

      {adding && (
        <form
          className="flex flex-wrap items-center gap-2 px-3.5 pb-3"
          onSubmit={(e) => { e.preventDefault(); if (key.trim()) void save(); }}
        >
          {keyFile ? (
            <div className="flex w-full flex-col gap-2">
              <Textarea
                autoComplete="off"
                autoFocus
                spellCheck={false}
                rows={5}
                aria-label={tr('ui.settings.providerKeys.labelServiceAccountKeyFile', { label })}
                placeholder={tr('ui.settings.providerKeys.pasteTheServiceAccountKey')}
                value={key}
                onChange={(e) => setKey(e.target.value)}
                disabled={!!busy}
                className="min-w-0 font-mono text-[12px]"
              />
              <label className="text-[12px] text-fg-dim">
                {tr('ui.settings.providerKeys.orChooseTheFile')}{' '}
                <input type="file" accept=".json,application/json" disabled={!!busy}
                  onChange={(e) => void readKeyFile(e.target.files?.[0])} className="text-[12px]" />
              </label>
              <p className="text-[12px] text-fg-dim">{tr('ui.settings.providerKeys.vertexProjectAndLocationNote')}</p>
            </div>
          ) : (
            <Input
              type="password"
              autoComplete="off"
              autoFocus
              aria-label={tr('ui.settings.providerKeys.labelApiKey', { label })}
              placeholder={tr('ui.settings.providerKeys.labelApiKey', { label })}
              value={key}
              onChange={(e) => setKey(e.target.value)}
              disabled={!!busy}
              className="min-w-0 flex-1 basis-[220px] md:h-9"
            />
          )}
          <button type="submit" disabled={!!busy || !key.trim()} className={primaryButtonClass}>
            {busy === 'save' ? tr('ui.settings.providerKeys.saving') : tr('ui.settings.providerKeys.saveKey')}
          </button>
          <button type="button" onClick={() => { setAdding(false); setKey(''); }} disabled={!!busy} className={quietButtonClass}>{tr('ui.settings.providerKeys.cancel')}</button>
          {KEY_URLS[row.id] && (
            <a href={KEY_URLS[row.id]} target="_blank" rel="noreferrer" className="w-full text-[12px] text-accent-ink hover:underline">
              {keyFile ? tr('ui.settings.providerKeys.createAServiceAccountKey') : tr('ui.settings.providerKeys.getALabelKey', { label })}
            </a>
          )}
        </form>
      )}

      {result && (
        <p role={result.ok ? 'status' : 'alert'} className={`px-3.5 pb-3 text-[12px] ${result.ok ? 'text-ok' : 'text-danger-ink'}`}>
          {result.message}
        </p>
      )}
    </div>
  );
}

/** Settings › Models and keys: the engine's key for each model provider. */
export function ProviderKeys() {
  const [list, setList] = useState<ProviderKeyList | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listProviderKeys().then(setList).catch((e) => setError(errorMessage(e, tr('ui.settings.providerKeys.couldNotLoadProviderKeys'))));
  }, []);

  if (error) return <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>;
  if (!list) return <p className="text-[13px] text-fg-dim">{tr('ui.settings.providerKeys.loading')}</p>;

  const replace = (next: ProviderKey) =>
    setList((cur) => cur && { ...cur, providers: cur.providers.map((p) => (p.id === next.id ? next : p)) });

  return (
    <>
      <Group>
        {list.providers.map((row) => (
          <ProviderRow key={row.id} row={row} canEdit={list.can_edit} shared={Boolean(list.shared)} onChange={replace} />
        ))}
      </Group>
      <p className="mt-3 max-w-[70ch] text-[12px] leading-relaxed text-fg-dim">
        {list.can_edit ? tr('ui.settings.providerKeys.savedKeysAreEncryptedOn') : tr('ui.settings.providerKeys.onlyTheAdminCanChange')}
        {tr('ui.settings.providerKeys.customBaseUrlTrusted')}
      </p>
    </>
  );
}
