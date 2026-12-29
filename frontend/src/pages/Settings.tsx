import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, Navigate, useLocation, useNavigate, useParams } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import type { AppList } from '@/lib/hostedApps';
import { useUser } from '@/context/AppContext';
import { useOptionalNotifications } from '@/context/NotificationsContext';
import { describeUpdateProgress } from '@/lib/updateProgress';
import { desktop, isDesktop, RELEASES_URL, type DesktopSettings, type UpdateProgress } from '@/lib/desktop';
import { hasDesktopUpdateStatusApi, useDesktopUpdate } from '@/hooks/useDesktopUpdate';
import { Toggle, NotificationPrefsCard } from '@/pages/Notifications';
import { useT, type MessageKey, tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';
import { useSystemInfo } from '@/hooks/useSystemInfo';
import { VoiceSettingsCard } from '@/components/VoiceSettingsCard';
import { ConnectionsSettings } from '@/components/connections/ConnectionsSettings';
import { ComputerAppsCard } from '@/components/ComputerAppsCard';
import { ComputerSandboxCard } from '@/components/ComputerSandboxCard';
import { ProviderKeys } from '@/components/settings/ProviderKeys';
import { CodingAgents } from '@/components/settings/CodingAgents';
import { HealthSettings } from '@/components/settings/Health';
import { ChatGPTPlanCard } from '@/components/settings/ChatGPTPlan';
import { AppearanceSettings } from '@/components/settings/Appearance';
import { MemorySettings } from '@/components/settings/Memory';
import { AssistantSettings } from '@/components/settings/Assistant';
import { SkillsSettings } from '@/components/settings/Skills';
import { UsageSettings } from '@/components/settings/Usage';
import { SwarmSettings } from '@/components/settings/Swarms';
import { PasswordChange } from '@/components/settings/PasswordChange';
import { SpokenRepliesSettings } from '@/components/settings/SpokenReplies';
import { OwnVoiceSettings } from '@/components/settings/OwnVoice';
import { ServerVoicesSettings } from '@/components/settings/ServerVoices';
import { PeopleSettings } from '@/components/settings/People';
import { AuditLog } from '@/components/settings/AuditLog';
import { ComputersSettings } from '@/components/settings/Computers';
import { DevicesSettings } from '@/components/settings/Devices';
import { SignInsSettings } from '@/components/settings/SignIns';
import { AppSettings } from '@/components/settings/AppSettings';
import { TailscaleSettings } from '@/components/settings/Tailscale';
import { AppIcon } from '@/components/hosted-apps/InstallApp';
import { openAppWindow } from '@/lib/hostedApps';
import { installedChanged, useInstalledApps } from '@/lib/installedApps';
import {
  Group, SectionHeader, SettingRow, SubHeading, buttonClass, quietButtonClass,
} from '@/components/settings/ui';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

const onWindows = typeof navigator !== 'undefined' && /Windows/i.test(navigator.userAgent);

const STATUS_TEXT = { starting: 'Starting', running: 'Running', stopped: 'Stopped', failed: 'Failed' } as const;

type SectionId = 'account' | 'appearance' | 'notifications' | 'models' | 'usage' | 'assistant' | 'memory' | 'voice' | 'apps' | 'computers' | 'devices' | 'people' | 'tailscale' | 'advanced' | 'health' | 'desktop' | 'engine';

/** Menu label key for each section. Typed so a new section can't ship without its label. */
const SECTION_KEY: Record<SectionId, MessageKey> = {
  account: 'settings.section.account', appearance: 'settings.section.appearance',
  notifications: 'settings.section.notifications', models: 'settings.section.models',
  usage: 'settings.section.usage', assistant: 'settings.section.assistant',
  memory: 'settings.section.memory', voice: 'settings.section.voice', apps: 'settings.section.apps',
  computers: 'settings.section.computers', devices: 'settings.section.devices', people: 'settings.section.people',
  tailscale: 'settings.section.tailscale',
  advanced: 'settings.section.advanced', health: 'settings.section.health', desktop: 'settings.section.desktop', engine: 'settings.section.engine',
};

interface SectionMeta {
  id: SectionId;
  label: string;
  group: string;
  /** Extra words the settings search matches. */
  keywords: string;
  desktopOnly?: boolean;
}

const SECTIONS: SectionMeta[] = [
  { id: 'account', get label() { return tr('ui.settings.account'); }, group: 'GENERAL', keywords: 'profile email name password export backup download data sign out devices signed in sessions phone browser laptop code qr another device new device log in login security developer api keys' },
  { id: 'devices', get label() { return tr('ui.settings.devices'); }, group: 'GENERAL', keywords: 'devices pair pairing sync syncing peer laptop desktop phone vm cloud computer server another device share agents chats projects memory group join code' },
  { id: 'appearance', get label() { return tr('ui.settings.appearance'); }, group: 'GENERAL', keywords: 'theme dark light system send enter motion animation language' },
  { id: 'notifications', get label() { return tr('ui.settings.notifications'); }, group: 'GENERAL', keywords: 'alerts bell push browser desktop phone approval question task finished failed reply inbox' },
  { id: 'models', get label() { return tr('ui.settings.modelsAndKeys'); }, group: 'AI', keywords: 'providers api key chatgpt plan subscription plus pro openai anthropic claude gemini google vertex gcp amazon bedrock ergo aws nvidia nemotron groq openrouter cerebras ollama coding agent cli claude code codex copilot opencode antigravity acp custom registry' },
  { id: 'usage', get label() { return tr('ui.settings.usage'); }, group: 'AI', keywords: 'cost spend tokens money bill price how much limits helpers swarm workers parallel sub agents subagents fan out budget concurrency how many at once' },
  { id: 'assistant', get label() { return tr('ui.settings.assistant'); }, group: 'AI', keywords: 'proactive check in brief morning quiet hours do not disturb interrupt alerts notifications push daily limit tokens main assistant question prompt timeout recommended wait countdown auto' },
  { id: 'memory', get label() { return tr('ui.settings.memory'); }, group: 'AI', keywords: 'remember memories personalization forget history what agents know about me tidy skills skill instructions learned how to slash commands playbook procedure reuse' },
  { id: 'voice', get label() { return tr('ui.settings.voice'); }, group: 'AI', keywords: 'input mic microphone speech transcription dictation spoken replies read aloud listen text to speech tts' },
  { id: 'apps', get label() { return tr('ui.settings.connectedApps'); }, group: 'AGENTS', keywords: 'connected apps github gmail google calendar drive docs sheets slides notion linear sentry sign in oauth connectors integrations mcp servers tools passwords credentials secrets tokens telegram slack discord teams microsoft whatsapp sms text message twilio phone bot email mail address imap smtp mailbox' },
  { id: 'computers', get label() { return tr('ui.settings.computers'); }, group: 'AGENTS', keywords: 'pc pair pairing my computer laptop desktop device link connect sandbox remote machine working folder files apps agents can use' },
  { id: 'people', get label() { return tr('ui.settings.people'); }, group: 'SERVER', keywords: 'users admin invite invitation members roles disable remove delete accounts email smtp reset spending limit cap budget audit log activity history who did what tool calls approvals sign ins security' },
  { id: 'tailscale', get label() { return tr('ui.tailscale.tailscale'); }, group: 'SERVER', keywords: 'tailnet vpn private network remote access from my phone away from home magicdns serve funnel public address webhooks https secure address wireguard' },
  { id: 'advanced', get label() { return tr('ui.settings.advanced'); }, group: 'SERVER', keywords: 'environment variables env setup server public url address web address speed service tier ultrafast pacing deliberate balanced fast hands websocket predicted outputs templated speculative countdown safety reviewer shell allowlist auto approve folders private network webhooks limits timeouts rate limit tool rounds swarm automation sharing public links apps' },
  { id: 'health', get label() { return tr('ui.settings.health'); }, group: 'SERVER', keywords: 'health check test diagnose diagnostics status working broken failing verify connection provider key sandbox email sms twilio fish audio fly troubleshoot problem' },
  { id: 'desktop', get label() { return tr('ui.settings.desktopApp'); }, group: 'THIS COMPUTER', keywords: 'startup windows login tray notifications hotkey quick ask update version upgrade', desktopOnly: true },
  { id: 'engine', get label() { return tr('ui.settings.engine'); }, group: 'THIS COMPUTER', keywords: 'server status restart log version database queue worker data folder' },
];

/** Old /settings#… links (from before sections had their own pages). */
const LEGACY_HASH: Record<string, string> = {
  'voice-input': 'voice',
  'mcp-servers': 'apps#mcp-servers',
  'connected-apps': 'apps',
  'saved-sign-ins': 'apps#saved-sign-ins',
  'chat-apps': 'apps#chat-apps',
};

/** Sections that moved into another one; old links land on the right part. */
const MOVED: Record<string, string> = {
  'sign-ins': 'account#devices',
  skills: 'memory#skills',
  swarms: 'usage#helpers',
  access: 'computers',
  'chat-apps': 'apps#chat-apps',
  email: 'apps#agent-email',
  audit: 'people#activity',
  proactivity: 'assistant',
  'quiet-hours': 'assistant',
  brief: 'assistant',
};
/** Where an anchor of the old Agent access page lives now. */
const MOVED_ANCHOR: Record<string, string> = {
  '#mcp-servers': 'apps#mcp-servers',
  '#saved-sign-ins': 'apps#saved-sign-ins',
};


/** A value written into script text: the quoted form, with nothing left that could end the script early. */
function safeForScript(value: string): string {
  return JSON.stringify(value).replace(/[<>/\u2028\u2029]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
}

function useDesktopPrefs(enabled: boolean) {
  const [prefs, setPrefs] = useState<DesktopSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!enabled) return;
    desktop.getSettings().then(setPrefs).catch((err: unknown) => {
      setError(tr('ui.settings.couldnTReadTheDesktop', { value: typeof err === 'string' ? err : err instanceof Error ? err.message : 'unknown error' }));
    });
  }, [enabled]);
  const update = async (patch: Parameters<typeof desktop.setSettings>[0]) => {
    setError(null);
    try {
      const next = await desktop.setSettings(patch);
      if (next) setPrefs(next);
    } catch (err) {
      setError(String(err));
    }
  };
  return { prefs, setPrefs, error, update };
}

function AccountSection() {
  const { user, logout } = useUser();
  const navigate = useNavigate();
  const [signingOut, setSigningOut] = useState(false);
  const [signOutError, setSignOutError] = useState<string | null>(null);

  const signOutEverywhere = async () => {
    setSigningOut(true);
    setSignOutError(null);
    try {
      await api.post('/auth/logout');
      logout();
      navigate('/');
    } catch (err) {
      setSignOutError(errorMessage(err, tr('ui.settings.couldNotSignOutOf')));
      setSigningOut(false);
    }
  };

  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState('');
  const exportData = async () => {
    setExporting(true);
    setExportError('');
    try {
      const res = await api.get('/account/export', { responseType: 'blob' });
      const url = URL.createObjectURL(res.data as Blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `cognitrix-export-${new Date().toISOString().slice(0, 10)}.json`;
      link.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setExportError(errorMessage(err, tr('ui.settings.couldNotExportYourData')));
    } finally {
      setExporting(false);
    }
  };

  const importInput = useRef<HTMLInputElement>(null);
  const [importing, setImporting] = useState(false);
  const [importShow, setImportShow] = useState(false);
  const [importNote, setImportNote] = useState<{ ok: boolean; text: string } | null>(null);
  const importData = async (file: File | undefined) => {
    if (!file) return;
    setImporting(true);
    setImportNote(null);
    try {
      const form = new FormData();
      form.append('file', file);
      form.append('show', importShow ? 'true' : 'false');
      const { data } = await api.post<{
        source_name: string; chats: number; already_here: number; left_out: number;
        memories: number; skills: number; agents: number; archived: boolean;
      }>('/account/import', form, { timeout: 600_000 });
      const parts = [`${data.chats} chats from ${data.source_name}`];
      if (data.memories) parts.push(tr('ui.settings.memoriesMemories', { memories: data.memories }));
      if (data.skills) parts.push(tr('ui.settings.skillsSkills', { skills: data.skills }));
      if (data.agents) parts.push(tr('ui.settings.agentsAgents', { agents: data.agents }));
      let text = `Brought in ${parts.join(', ')}.`;
      if (data.already_here) text += ` ${data.already_here} were already here.`;
      if (data.left_out) text += ` ${data.left_out} were left out (too many for one import).`;
      if (data.chats && data.archived) text += ' They are in your archived chats and show up in search. The nightly review will suggest memories from them.';
      setImportNote({ ok: true, text });
    } catch (err) {
      setImportNote({ ok: false, text: errorMessage(err, tr('ui.settings.couldNotImportThatFile')) });
    } finally {
      setImporting(false);
      if (importInput.current) importInput.current.value = '';
    }
  };

  return (
    <>
      <SectionHeader title={tr('ui.settings.account')} description={tr('ui.settings.whoYouReSignedIn')} />
      <Group>
        <SettingRow
          label={user?.name}
          detail={<span className="font-mono text-[11.5px]">{user?.email}</span>}
          lead={(
            <span className="grid h-9 w-9 flex-none place-items-center rounded-full border border-line bg-panel-2 text-[13px] font-bold text-accent-ink">
              {(user?.name?.[0] || 'U').toUpperCase()}
            </span>
          )}
        />
        <PasswordChange />
        <SettingRow label={tr('ui.settings.cognitrixApiKeys')} detail={tr('ui.settings.forScriptsAndOtherApps')}>
          <Link to="/api-keys" className={buttonClass}>{tr('ui.settings.manage')}</Link>
        </SettingRow>
        <SettingRow
          label={tr('ui.settings.exportYourData')}
          detail={tr('ui.settings.oneFileWithYourAgents')}
        >
          <button type="button" onClick={exportData} disabled={exporting} className={buttonClass}>
            {exporting ? tr('ui.settings.preparing') : tr('ui.settings.download')}
          </button>
        </SettingRow>
        {exportError && <p role="alert" className="px-3.5 pb-3 text-[12px] text-danger-ink">{exportError}</p>}
        <SettingRow
          label={tr('ui.settings.bringInYourChats')}
          detail={tr('ui.settings.fromAChatgptClaudeOr')}
        >
          <label className="mr-2 inline-flex items-center gap-1.5 text-[12px] text-fg-dim">
            <input type="checkbox" checked={importShow} onChange={(e) => setImportShow(e.target.checked)} className="accent-[var(--accent)]" />
            {tr('ui.settings.showThemInMyChat')}
          </label>
          <input ref={importInput} type="file" accept=".zip,.json,application/zip,application/json" className="hidden"
            aria-label={tr('ui.settings.exportFileToBringIn')} onChange={(e) => void importData(e.target.files?.[0])} />
          <button type="button" onClick={() => importInput.current?.click()} disabled={importing} className={buttonClass}>
            {importing ? tr('ui.settings.importing') : tr('ui.settings.chooseFile')}
          </button>
        </SettingRow>
        <SettingRow
          label={tr('ui.settings.sendPagesToCognitrix')}
          detail={tr('ui.settings.dragThisButtonToYour')}
        >
          <a
            ref={(node) => {
              // Set directly: React refuses javascript: addresses in href.
              node?.setAttribute('href', `javascript:(()=>{const s=String(getSelection()||'');window.open(${safeForScript(window.location.origin)}+'/home?new=1&shared_text='+encodeURIComponent(document.title+'\\n'+location.href+(s?'\\n\\n'+s:'')),'_blank')})()`);
            }}
            onClick={(e) => e.preventDefault()}
            className={cn(buttonClass, 'cursor-grab')}
            title={tr('ui.settings.dragMeToTheBookmarks')}
          >
            {tr('ui.settings.sendToCognitrix')}
          </a>
        </SettingRow>
        {importNote && (
          <p role={importNote.ok ? 'status' : 'alert'} className={cn('px-3.5 pb-3 text-[12px]', importNote.ok ? 'text-fg-dim' : 'text-danger-ink')}>{importNote.text}</p>
        )}
      </Group>

      <SubHeading className="mt-7">{tr('ui.settings.dangerZone')}</SubHeading>
      <Group danger>
        <SettingRow
          label={tr('ui.settings.signOutOfAllDevices')}
          detail={tr('ui.settings.endsEverySessionHereAnd')}
        >
          <button
            type="button"
            onClick={signOutEverywhere}
            disabled={signingOut}
            className="inline-flex h-9 items-center rounded-lg border border-danger/50 px-3 text-[12.5px] font-medium text-danger-ink hover:bg-danger/10 disabled:opacity-60 md:h-8"
          >
            {signingOut ? tr('ui.settings.signingOut') : tr('ui.settings.signOutEverywhere')}
          </button>
        </SettingRow>
        {signOutError && <p role="alert" className="px-3.5 pb-3 text-[12px] text-danger-ink">{signOutError}</p>}
      </Group>
    </>
  );
}

/** The folder agents work in on this machine, their own computer, and the apps they may use. */
function ComputerAccess({ desktopApp }: { desktopApp: boolean }) {
  const { info, reload } = useSystemInfo();
  const { prefs, setPrefs } = useDesktopPrefs(desktopApp);

  const changeFolder = async () => {
    const folder = await desktop.pickWorkingFolder();
    if (folder) {
      setPrefs((p) => (p ? { ...p, working_folder: folder } : p));
      // The engine restarts to pick it up; ask again once it's back.
      setTimeout(reload, 4000);
    }
  };

  return (
    <>
      <SubHeading className="mt-7">{tr('ui.settings.workingFolder')}</SubHeading>
      <Group>
        <SettingRow
          label={<span className="break-all font-mono text-[12.5px] font-normal">{info?.working_folder ?? prefs?.working_folder ?? '…'}</span>}
          detail={desktopApp
            ? tr('ui.settings.shellCommandsAndFileTools')
            : tr('ui.settings.agentsReadAndChangeFiles')}
        >
          {desktopApp && (
            <>
              <button type="button" onClick={() => desktop.openFolder('working')} className={quietButtonClass}>{tr('ui.settings.open')}</button>
              <button type="button" onClick={changeFolder} className={buttonClass}>{tr('ui.settings.change')}</button>
            </>
          )}
        </SettingRow>
      </Group>

      <SubHeading className="mt-7">{tr('ui.settings.agentsComputer')}</SubHeading>
      <div id="computer-sandbox" className="scroll-mt-4 rounded-[12px] border border-line bg-panel p-3.5">
        <ComputerSandboxCard />
      </div>

      <SubHeading className="mt-7">{tr('ui.settings.appsAgentsCanUse')}</SubHeading>
      <div id="computer-apps" className="scroll-mt-4 rounded-[12px] border border-line bg-panel p-3.5">
        <ComputerAppsCard />
      </div>
    </>
  );
}

const reason = (err: unknown, fallback: string) =>
  (typeof err === 'string' ? err : err instanceof Error ? err.message : fallback);

function UpdateProgressBar({ progress }: { progress: UpdateProgress }) {
  const { text, percent } = describeUpdateProgress(progress);
  const valueText =
    progress.phase === 'installing' && !progress.version
      ? tr('ui.titleBar.update.installing')
      : text;
  return (
    <div className="px-3.5 pb-3">
      <div
        role="progressbar"
        aria-label={tr('ui.settings.updates.progressLabel')}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent ?? undefined}
        aria-valuetext={valueText}
        className="h-1.5 overflow-hidden rounded-full bg-line"
      >
        {percent === null
          ? <div className="h-full w-1/3 animate-pulse rounded-full bg-accent-ink" />
          : <div className="h-full rounded-full bg-accent-ink transition-[width] duration-150" style={{ width: `${percent}%` }} />}
      </div>
      {progress.phase !== 'installing' && (
        <p className="mt-1.5 font-mono text-[12px] text-fg-dim">{text}</p>
      )}
    </div>
  );
}

/** Settings › Desktop app: the installed version and the button that updates it. */
function UpdateRow() {
  const { status, hydrated, checking, error, install, check } = useDesktopUpdate();
  const [checkedByHand, setCheckedByHand] = useState(false);
  const [legacyFallbackChecked, setLegacyFallbackChecked] = useState(false);
  const legacyFallbackStartedRef = useRef(false);

  const phase = status?.phase ?? 'idle';
  const downloading = phase === 'downloading';
  const installing = phase === 'installing';
  const ready = phase === 'ready' && Boolean(status?.version?.trim());
  const failed = phase === 'error';
  const legacyCheckFailed = Boolean(
    !hasDesktopUpdateStatusApi() && error && status?.phase === 'idle' && !status.enabled,
  );

  const pendingLegacyCheck =
    !legacyFallbackChecked &&
    hydrated &&
    !hasDesktopUpdateStatusApi() &&
    !checking &&
    !error &&
    (!status || (status.phase === 'idle' && !status.enabled));

  // Older desktop shells without `update_status` only populate availability via `check_for_update`.
  // Guard with a ref because `check()` synchronously notifies `useSyncExternalStore` at SyncLane,
  // which can otherwise preempt the DefaultLane `setLegacyFallbackChecked(true)` update.
  useEffect(() => {
    if (pendingLegacyCheck && !legacyFallbackStartedRef.current) {
      legacyFallbackStartedRef.current = true;
      setLegacyFallbackChecked(true);
      void check();
    }
  }, [pendingLegacyCheck, check]);

  useEffect(() => {
    if (status?.version || failed || legacyCheckFailed) {
      setCheckedByHand(false);
    }
  }, [status?.version, failed, legacyCheckFailed]);

  const handleCheck = async () => {
    const info = await check();
    setCheckedByHand(Boolean(info && info.enabled && !info.available));
  };

  const detail = !hydrated || checking || pendingLegacyCheck
    ? tr('ui.settings.updates.checking')
    : failed || legacyCheckFailed
      ? tr('ui.titleBar.update.failed')
      : !status
        ? (error ? tr('ui.titleBar.update.failed') : tr('ui.settings.updates.checksTwiceADay'))
        : !status.enabled
          ? tr('ui.settings.updates.noSelfUpdate')
          : downloading
            ? status.version
              ? tr('ui.settings.updates.downloadingBackground', { version: status.version })
              : tr('ui.settings.updates.downloadingBackgroundGeneric')
            : installing
              ? status.version
                ? tr('ui.settings.updates.installingVersion', { version: status.version })
                : tr('ui.titleBar.update.installing')
              : ready && status.version
                ? tr('ui.settings.updates.versionReady', { version: status.version })
                : checkedByHand
                  ? tr('ui.settings.updates.newest')
                  : tr('ui.settings.updates.checksTwiceADay');

  const progress: UpdateProgress | null =
    downloading || installing
      ? {
          phase: installing ? 'installing' : 'downloading',
          version: status?.version ?? '',
          downloaded: status?.downloaded ?? 0,
          total: status?.total ?? null,
        }
      : null;

  return (
    <>
      <SettingRow label={tr('ui.settings.versionCurrent', { current: status?.current || '…' })} detail={detail}>
        {hydrated && !checking && !pendingLegacyCheck && !legacyCheckFailed && status && !status.enabled && (
          <button
            type="button"
            onClick={() => void desktop.openExternal(RELEASES_URL).catch(() => {})}
            className={buttonClass}
          >
            {tr('ui.settings.openReleases')}
          </button>
        )}
        {hydrated && !pendingLegacyCheck && (!status || status.enabled || legacyCheckFailed) && !ready && !downloading && !installing && (
          <div className="flex flex-wrap items-center gap-2">
            {failed && status?.version && (
              <button type="button" onClick={() => void install()} disabled={checking} className={buttonClass}>
                {tr('ui.settings.updates.retry')}
              </button>
            )}
            <button type="button" onClick={() => void handleCheck()} disabled={checking} className={buttonClass}>
              {checking ? tr('ui.settings.checking') : tr('ui.settings.checkForUpdates')}
            </button>
          </div>
        )}
        {status?.enabled && downloading && (
          <button type="button" disabled className={buttonClass}>
            {tr('ui.settings.downloading')}
          </button>
        )}
        {status?.enabled && (ready || installing) && (
          <button type="button" onClick={() => void install()} disabled={installing} className={buttonClass}>
            {installing ? tr('ui.settings.installing') : tr('ui.settings.installAndRestart')}
          </button>
        )}
      </SettingRow>
      {progress && <UpdateProgressBar progress={progress} />}
      {error && <p role="alert" className="px-3.5 py-2 text-[12.5px] text-danger-ink">{error}</p>}
    </>
  );
}

/** Settings › Desktop app: the apps installed on this computer from their pages. */
function InstalledAppsGroup() {
  const { apps, reload } = useInstalledApps();
  const [error, setError] = useState('');
  const [icons, setIcons] = useState<Record<string, string>>({});
  useEffect(() => {
    if (apps.length === 0) return;
    let live = true;
    api.get<AppList>('/hosted-apps')
      .then(({ data }) => { if (live) setIcons(Object.fromEntries(data.apps.map((a) => [a.slug, a.icon_url ?? '']))); })
      .catch(() => undefined);
    return () => { live = false; };
  }, [apps.length]);
  const remove = async (slug: string) => {
    setError('');
    try {
      await desktop.uninstallApp(slug);
      installedChanged();
      void reload();
    } catch (err) {
      setError(reason(err, tr('ui.settings.couldNotUninstallIt')));
    }
  };
  return (
    <>
      <SectionHeader title={tr('ui.settings.installedApps')} description={tr('ui.settings.appsAgentsBuiltThatYou')} />
      <Group>
        {apps.length === 0 ? (
          <p className="px-3.5 py-3 text-[13px] text-fg-dim">{tr('ui.settings.noneYetOpenAnApp')}</p>
        ) : apps.map((a) => (
          <SettingRow key={a.slug} label={a.title} lead={<AppIcon title={a.title} slug={a.slug} src={icons[a.slug] || undefined} size={28} />}
            detail={`${a.place}${a.tray_allowed ? ' · tray icon' : ''}`}>
            <button type="button" onClick={() => void openAppWindow(a)} className={quietButtonClass}>{tr('ui.settings.open')}</button>
            <button type="button" onClick={() => void remove(a.slug)} className={buttonClass}>{tr('ui.settings.uninstall')}</button>
          </SettingRow>
        ))}
      </Group>
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
    </>
  );
}

function DesktopSection() {
  const { prefs, error, update } = useDesktopPrefs(true);
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null);
  const sendTest = async () => {
    setTestResult(null);
    try {
      await desktop.testNotification();
      setTestResult({ ok: true, text: 'Sent. If nothing appeared, check Focus / Do not disturb in your system settings.' });
    } catch (err) {
      setTestResult({ ok: false, text: typeof err === 'string' ? err : err instanceof Error ? err.message : tr('ui.settings.notificationNotShown') });
    }
  };
  return (
    <>
      <SectionHeader title={tr('ui.settings.desktopApp')} description={tr('ui.settings.howTheAppBehavesOn')} />
      {!prefs ? (
        !error && <p className="text-[13px] text-fg-dim">{tr('ui.settings.loading')}</p>
      ) : (
        <Group>
          <SettingRow label={onWindows ? tr('ui.settings.startWithWindows') : tr('ui.settings.startAtLogin')} detail={tr('ui.settings.addsCognitrixToYourStartup')}>
            <Toggle label={onWindows ? tr('ui.settings.startWithWindows') : tr('ui.settings.startAtLogin')} checked={prefs.start_with_windows} onChange={(v) => update({ start_with_windows: v })} />
          </SettingRow>
          <SettingRow label={tr('ui.settings.keepRunningInTheTray')} detail={tr('ui.settings.tasksKeepRunningWhileThe')}>
            <Toggle label={tr('ui.settings.keepRunningInTheTray')} checked={prefs.close_to_tray} onChange={(v) => update({ close_to_tray: v })} />
          </SettingRow>
          {prefs.agent_cursor !== undefined && (
            <SettingRow label={tr('ui.settings.showTheAgentCursor')} detail={tr('ui.settings.showsWhereAnAgentClicks')}>
              <Toggle label={tr('ui.settings.showTheAgentCursor')} checked={prefs.agent_cursor} onChange={(v) => update({ agent_cursor: v })} />
            </SettingRow>
          )}
          <SettingRow
            label={onWindows ? tr('ui.settings.windowsNotifications') : tr('ui.settings.systemNotifications')}
            detail={<>{tr('ui.settings.chooseWhichEventsUnder')}{' '}<Link to="/settings/notifications" className="text-accent-ink hover:underline">{tr('ui.settings.notifications')}</Link></>}
          >
            <button type="button" onClick={() => void sendTest()} className={quietButtonClass}>{tr('ui.settings.sendTest')}</button>
            <Toggle label={onWindows ? tr('ui.settings.windowsNotifications') : tr('ui.settings.systemNotifications')} checked={prefs.notify_desktop} onChange={(v) => update({ notify_desktop: v })} />
          </SettingRow>
          {testResult && (
            <p role={testResult.ok ? 'status' : 'alert'} className={cn('px-3.5 py-2 text-[12.5px]', testResult.ok ? 'text-fg-dim' : 'text-danger-ink')}>
              {testResult.text}
            </p>
          )}
          <SettingRow label={tr('ui.settings.quickAskHotkey')} detail={tr('ui.settings.opensASmallAskBox')}>
            <div className="flex flex-wrap items-center justify-end gap-2">
              <kbd className="rounded border border-line px-2 py-0.5 font-mono text-[11.5px]">
                {prefs.quick_ask_shortcut.replace(/\+/g, ' ')}
              </kbd>
              {prefs.quick_ask_computer_shortcut && (
                <>
                  <span className="text-[11.5px] text-fg-dim">{tr('ui.settings.quickAskComputerLabel')}</span>
                  <kbd
                    className="rounded border border-line px-2 py-0.5 font-mono text-[11.5px]"
                    title={tr('ui.settings.quickAskComputerHotkey')}
                  >
                    {prefs.quick_ask_computer_shortcut.replace(/\+/g, ' ')}
                  </kbd>
                </>
              )}
            </div>
          </SettingRow>
          <UpdateRow />
        </Group>
      )}
      {error && <p role="alert" className="mt-2 text-[12.5px] text-danger-ink">{error}</p>}
      <div className="mt-6"><InstalledAppsGroup /></div>
    </>
  );
}

function EngineSection({ desktopApp }: { desktopApp: boolean }) {
  const engine = useOptionalNotifications()?.engine ?? null;
  const { info } = useSystemInfo();
  const engineState = engine?.status ?? (info ? 'running' : 'starting');
  const engineAddress = engine?.url?.replace(/^https?:\/\//, '') ?? window.location.host;
  const dot = engineState === 'running' ? 'bg-ok' : engineState === 'starting' ? 'bg-warn' : 'bg-danger';
  const value = (v: ReactNode) => <span className="break-all text-right font-mono text-[12px]">{v}</span>;

  return (
    <>
      <SectionHeader
        title={desktopApp ? tr('ui.settings.engine') : tr('ui.settings.server')}
        description={desktopApp ? tr('ui.settings.theEngineRunsYourAgents') : tr('ui.settings.theCognitrixServerYourAgents')}
      />
      <Group>
        <SettingRow
          label={STATUS_TEXT[engineState]}
          detail={<span className="font-mono text-[11.5px]">{engineAddress}{' '}{tr('ui.settings.v')}{info?.version ?? '…'}</span>}
          lead={<span aria-hidden="true" className={cn('ml-1 h-2 w-2 flex-none rounded-full', dot)} />}
        >
          {desktopApp && (
            <>
              <button type="button" onClick={() => desktop.openFolder('logs')} className={quietButtonClass}>{tr('ui.settings.openLog')}</button>
              <button type="button" onClick={() => desktop.restartEngine()} className={buttonClass}>{tr('ui.settings.restart')}</button>
            </>
          )}
        </SettingRow>
        {engine?.error && <p role="alert" className="px-3.5 py-2 text-[12.5px] text-danger-ink">{engine.error}</p>}
        <SettingRow label={tr('ui.settings.database')}>{value(info ? (info.database === 'sqlite' ? 'SQLite' : info.database) : '…')}</SettingRow>
        <SettingRow label={tr('ui.settings.taskQueue')}>
          {value(info ? `${info.task_queue === 'filesystem' ? 'local queue' : 'Redis'}${info.worker_running == null ? '' : info.worker_running ? ' · worker running' : ' · worker idle'}` : '…')}
        </SettingRow>
        <SettingRow label={tr('ui.settings.dataFolder')}>
          {desktopApp ? (
            <button type="button" onClick={() => desktop.openFolder('data')} className="hover:underline">{value(info?.data_folder ?? '…')}</button>
          ) : value(info?.data_folder ?? '…')}
        </SettingRow>
      </Group>
    </>
  );
}

function AppearanceSection() {
  const t = useT();
  return (
    <>
      <SectionHeader title={t('settings.section.appearance')} description={t('appearance.description')} />
      <AppearanceSettings />
    </>
  );
}

function SectionBody({
  id,
  desktopApp,
  admin,
  embedded = false,
  anchor,
}: {
  id: SectionId;
  desktopApp: boolean;
  admin: boolean;
  embedded?: boolean;
  anchor?: string;
}) {
  switch (id) {
    case 'account':
      return (
        <>
          <AccountSection />
          <SubHeading className="mt-7"><span id="devices" className="scroll-mt-4">{tr('ui.settings.devices')}</span></SubHeading>
          <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.settings.devicesSignedInToYour')}</p>
          <SignInsSettings />
        </>
      );
    case 'appearance':
      return <AppearanceSection />;
    case 'notifications':
      return (<><SectionHeader title={tr('ui.settings.notifications')} description={tr('ui.settings.chooseWhichEventsReachYou')} /><NotificationPrefsCard /><AppSettings page="notifications" /></>);
    case 'models':
      return (<><SectionHeader title={tr('ui.settings.modelsAndKeys')} description={tr('ui.settings.yourChatgptPlanAndApi')} /><ChatGPTPlanCard /><CodingAgents /><ProviderKeys /><AppSettings page="models" /></>);
    case 'usage':
      return (
        <>
          <SectionHeader title={tr('ui.settings.usageAndLimits')} description={tr('ui.settings.whatYourAgentsHaveUsed')} />
          <UsageSettings />
          <SubHeading className="mt-7"><span id="helpers" className="scroll-mt-4">{tr('ui.settings.helpers')}</span></SubHeading>
          <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.settings.howManyWorkersAnAgent')}</p>
          <SwarmSettings />
        </>
      );
    case 'assistant':
      return (<><SectionHeader title={tr('ui.settings.assistant')} description={tr('ui.settings.howMuchYourMainAssistant')} /><AssistantSettings /></>);
    case 'memory':
      return (
        <>
          <SectionHeader title={tr('ui.settings.memoryAndSkills')} description={tr('ui.settings.whatYourAgentsRememberAbout_6b86')} />
          <MemorySettings />
          <SubHeading className="mt-7"><span id="skills" className="scroll-mt-4">{tr('ui.settings.skills')}</span></SubHeading>
          <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.settings.instructionsYourAgentsLoadWhen')}</p>
          <SkillsSettings />
        </>
      );
    case 'voice':
      return (
        <>
          <SectionHeader title={tr('ui.settings.voice')} description={tr('ui.settings.talkToYourAgentsAnd')} />
          <SubHeading>{tr('ui.settings.voiceInput')}</SubHeading>
          <div className="rounded-[12px] border border-line bg-panel p-3.5"><VoiceSettingsCard /></div>
          <SubHeading className="mt-7">{tr('ui.settings.spokenReplies')}</SubHeading>
          <SpokenRepliesSettings />
          <SubHeading className="mt-7">{tr('ui.settings.yourOwnVoice')}</SubHeading>
          <OwnVoiceSettings />
          {admin && (
            <ServerVoicesSettings
              heading={<SubHeading className="mt-7">{tr('ui.settings.serverVoices.voicesOnTheServersFish')}</SubHeading>} />
          )}
        </>
      );
    case 'apps':
      return <ConnectionsSettings embedded={embedded} initialAnchor={anchor} />;
    case 'devices':
      return (
        <>
          <SectionHeader title={tr('ui.settings.devices')} description={tr('ui.settings.devicesDescription')} />
          <DevicesSettings />
        </>
      );
    case 'computers':
      return (
        <>
          <SectionHeader title={tr('ui.settings.computers')} description={tr('ui.settings.computersAgentsCanWorkOn')} />
          <ComputersSettings />
          <ComputerAccess desktopApp={desktopApp} />
          <AppSettings page="computers" />
        </>
      );
    case 'people':
      return (
        <>
          <SectionHeader
            title={admin ? tr('ui.settings.peopleAndActivity') : tr('ui.settings.activity')}
            description={admin ? tr('ui.settings.whoHasAnAccountOn_2d6b') : tr('ui.settings.whoDidWhatOnThis')}
          />
          {admin && <PeopleSettings />}
          {admin && <AppSettings page="people" />}
          {admin && <SubHeading className="mt-7"><span id="activity" className="scroll-mt-4">{tr('ui.settings.activity')}</span></SubHeading>}
          <AuditLog />
        </>
      );
    case 'tailscale':
      return <TailscaleSettings />;
    case 'advanced':
      return (<><SectionHeader title={tr('ui.settings.advanced')} description={tr('ui.settings.advancedDescription')} /><AppSettings page="advanced" /></>);
    case 'health': return <HealthSettings />;
    case 'desktop': return <DesktopSection />;
    case 'engine': return <EngineSection desktopApp={desktopApp} />;
  }
}

function SearchBox({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const t = useT();
  return (
    <label className="flex h-10 items-center gap-2 rounded-lg border border-line bg-bg px-2.5 text-fg-dim focus-within:border-accent md:h-9">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" />
      </svg>
      <input
        type="search"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={t('settings.search')}
        aria-label={t('settings.search')}
        className="min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-fg-dim"
      />
    </label>
  );
}

function matches(section: SectionMeta, query: string) {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const hay = `${section.label} ${section.keywords}`.toLowerCase();
  return q.split(/\s+/).every((word) => hay.includes(word));
}

export interface SettingsProps {
  embedded?: boolean;
  initialSection?: string;
  anchor?: string;
  highlightKeys?: string[];
}

function resolveSectionTarget(
  raw: string | undefined,
  visible: SectionMeta[],
): { section: SectionId; anchor: string } {
  const fallback = visible[0]?.id ?? 'account';
  if (!raw) return { section: fallback, anchor: '' };
  const [rawName, rawHash = ''] = raw.trim().split('#');
  const name = rawName.trim().toLowerCase();
  const mapped = MOVED[name];
  if (mapped) {
    const [mappedSection, mappedAnchor = ''] = mapped.split('#');
    const found = visible.find((s) => s.id === mappedSection);
    return {
      section: found?.id ?? fallback,
      anchor: rawHash || mappedAnchor,
    };
  }
  const found = visible.find((s) => s.id === name);
  return { section: found?.id ?? fallback, anchor: rawHash };
}

export default function Settings({
  embedded = false,
  initialSection,
  anchor,
  highlightKeys,
}: SettingsProps = {}) {
  const desktopApp = isDesktop();
  const { section } = useParams<{ section?: string }>();
  const location = useLocation();
  const [query, setQuery] = useState('');
  const t = useT();
  const { user } = useUser();
  const admin = Boolean(user?.is_admin) && !desktopApp;
  const contentRef = useRef<HTMLDivElement>(null);

  const visible = useMemo(
    () => SECTIONS.filter((s) => desktopApp || !s.desktopOnly),
    [desktopApp],
  );
  const [localSection, setLocalSection] = useState<SectionId>(
    () => resolveSectionTarget(initialSection, visible).section,
  );
  const [localAnchor, setLocalAnchor] = useState<string>(
    () => (anchor ?? resolveSectionTarget(initialSection, visible).anchor).replace(/^#/, ''),
  );

  // Sync section and derived anchor when embedded props update.
  useEffect(() => {
    if (!embedded) return;
    if (initialSection !== undefined) {
      const resolved = resolveSectionTarget(initialSection, visible);
      setLocalSection(resolved.section);
      setLocalAnchor((anchor ?? resolved.anchor).replace(/^#/, ''));
    } else if (anchor !== undefined) {
      setLocalAnchor(anchor.replace(/^#/, ''));
    }
  }, [embedded, initialSection, anchor, visible]);

  const shown = visible.filter(
    (s) => matches(s, query) || t(SECTION_KEY[s.id]).toLowerCase().includes(query.trim().toLowerCase()),
  );
  const routeSection = section ?? (initialSection ? resolveSectionTarget(initialSection, visible).section : undefined);
  const active = embedded
    ? (visible.find((s) => s.id === localSection) ?? visible[0])
    : visible.find((s) => s.id === routeSection);

  // Wide screens with no section picked show the first one.
  const current = active ?? visible[0];
  const effectiveAnchor = (
    anchor ? anchor.replace(/^#/, '') : embedded ? localAnchor : location.hash.slice(1)
  ).trim();

  // Scroll an anchor (route #hash or anchor prop) inside the section into view once it renders.
  useEffect(() => {
    if (!effectiveAnchor) return;
    const timer = window.setTimeout(() => {
      const root = contentRef.current;
      const byId = document.getElementById(effectiveAnchor);
      const byAttr = root
        ? Array.from(root.querySelectorAll<HTMLElement>('[data-anchor]'))
            .find((el) => el.getAttribute('data-anchor') === effectiveAnchor)
        : null;
      (byId ?? byAttr)?.scrollIntoView?.({ block: 'start' });
    }, 150);
    return () => window.clearTimeout(timer);
  }, [effectiveAnchor, current.id]);

  // Temporarily highlight settings updated by the assistant.
  const highlightSig = highlightKeys?.join('\0') ?? '';
  useEffect(() => {
    if (!highlightKeys?.length) return;
    const keys = new Set(highlightKeys.map((k) => k.trim()).filter(Boolean));
    if (keys.size === 0) return;
    const touched = new Set<HTMLElement>();
    const apply = () => {
      const root: ParentNode = contentRef.current ?? document;
      root.querySelectorAll<HTMLElement>('[data-setting-key], [id]').forEach((el) => {
        const key = el.getAttribute('data-setting-key');
        if ((key && keys.has(key)) || (el.id && keys.has(el.id))) {
          el.classList.add('cx-stage-just-updated');
          touched.add(el);
        }
      });
    };
    apply();
    const retryTimer = window.setTimeout(apply, 150);
    const clearTimer = window.setTimeout(() => {
      touched.forEach((el) => el.classList.remove('cx-stage-just-updated'));
      touched.clear();
    }, 2500);
    return () => {
      window.clearTimeout(retryTimer);
      window.clearTimeout(clearTimer);
      touched.forEach((el) => el.classList.remove('cx-stage-just-updated'));
      touched.clear();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightSig, current.id]);

  if (!embedded) {
    if (!routeSection) {
      const legacy = LEGACY_HASH[location.hash.slice(1)];
      if (legacy) return <Navigate to={`/settings/${legacy}`} replace />;
    } else if (!active) {
      const moved = (routeSection === 'access' && MOVED_ANCHOR[location.hash]) || MOVED[routeSection];
      return <Navigate to={moved ? `/settings/${moved}` : '/settings'} replace />;
    }
  }

  const groups = Array.from(new Set(shown.map((s) => s.group)));
  const GROUP_KEY: Record<string, MessageKey> = {
    GENERAL: 'settings.group.general', AI: 'settings.group.ai', AGENTS: 'settings.group.agents',
    SERVER: 'settings.group.server', 'THIS COMPUTER': 'settings.group.computer',
  };
  const groupLabel = (g: string) => t(g === 'THIS COMPUTER' && !desktopApp ? 'settings.group.system' : GROUP_KEY[g]);
  const labelFor = (s: SectionMeta) =>
    t(s.id === 'engine' && !desktopApp ? 'settings.section.server' : s.id === 'people' && !admin ? 'settings.section.audit' : SECTION_KEY[s.id]);

  if (embedded) {
    return (
      <div ref={contentRef} className="flex h-full min-h-0 min-w-0 flex-1 flex-col bg-bg text-fg">
        <div className="flex flex-none items-center gap-2 border-b border-line bg-panel px-3 py-2">
          <select
            aria-label={tr('ui.settings.settingsSections')}
            value={current.id}
            onChange={(e) => {
              setLocalSection(e.target.value as SectionId);
              setLocalAnchor('');
            }}
            className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-bg px-2.5 text-[13px] font-medium text-fg outline-none focus:border-accent md:h-8"
          >
            {Array.from(new Set(visible.map((s) => s.group))).map((g) => (
              <optgroup key={g} label={groupLabel(g)}>
                {visible.filter((s) => s.group === g).map((s) => (
                  <option key={s.id} value={s.id}>{labelFor(s)}</option>
                ))}
              </optgroup>
            ))}
          </select>
        </div>
        <main className="min-h-0 min-w-0 flex-1 overflow-y-auto" aria-label={labelFor(current)}>
          <div className="w-full px-4 py-4">
            <SectionBody key={current.id} id={current.id} desktopApp={desktopApp} admin={admin} embedded anchor={effectiveAnchor} />
          </div>
        </main>
      </div>
    );
  }

  return (
    <div ref={contentRef} className="flex h-full min-h-0 min-w-0 flex-1 bg-bg text-fg">
      {/* Section menu: a column on wide screens, the whole page on phones until a section is picked. */}
      <nav
        aria-label={tr('ui.settings.settingsSections')}
        className={cn(
          'min-h-0 flex-none overflow-y-auto border-line md:flex md:w-[232px] md:flex-col md:border-r md:px-2.5 md:py-5',
          active ? 'hidden' : 'flex w-full flex-col px-4 py-5',
        )}
      >
        <h1 className="mb-3 ml-10 px-1 text-[22px] font-semibold md:sr-only">{t('settings.title')}</h1>
        <div className="mb-2 md:mx-1">
          <SearchBox value={query} onChange={setQuery} />
        </div>
        {groups.map((g) => (
          <div key={g} className="md:contents">
            <div className="px-2.5 pb-1.5 pt-4 text-[12px] font-medium text-fg-dim md:pt-3.5">{groupLabel(g)}</div>
            <div className="overflow-hidden rounded-[12px] border border-line bg-panel md:contents">
              {shown.filter((s) => s.group === g).map((s) => (
                <Link
                  key={s.id}
                  to={`/settings/${s.id}`}
                  aria-current={current.id === s.id ? 'page' : undefined}
                  className={cn(
                    'flex items-center gap-2 border-t border-line px-3.5 py-3 text-[14px] first:border-t-0 md:rounded-lg md:border-t-0 md:px-2.5 md:py-[7px] md:text-[13px]',
                    current.id === s.id
                      ? 'md:bg-panel-2 md:font-medium md:text-fg md:shadow-[inset_2px_0_0_rgb(var(--accent-rgb))]'
                      : 'md:text-fg-dim md:hover:bg-panel-2 md:hover:text-fg',
                  )}
                >
                  <span className="flex-1">{labelFor(s)}</span>
                  <span aria-hidden="true" className="text-fg-dim md:hidden">›</span>
                </Link>
              ))}
            </div>
          </div>
        ))}
        {shown.length === 0 && <p className="px-2.5 pt-4 text-[13px] text-fg-dim">{t('settings.noMatch', { query })}</p>}
      </nav>

      <main
        className={cn('min-h-0 min-w-0 flex-1 overflow-y-auto', active ? 'block' : 'hidden md:block')}
        aria-label={labelFor(current)}
      >
        <div className="w-full max-w-[780px] px-9 py-6 max-md:px-4 max-md:py-4">
          <div className="mb-3 flex items-center justify-between gap-2">
            {active ? (
              <Link to="/settings" className="ml-11 inline-flex h-9 items-center gap-1.5 text-[13px] text-fg-dim hover:text-fg md:hidden">
                <span aria-hidden="true">←</span> {t('settings.title')}
              </Link>
            ) : <span className="md:hidden" />}
            <DockToStageButton kind="settings" sub={current.id} className="ml-auto" />
          </div>
          <SectionBody key={current.id} id={current.id} desktopApp={desktopApp} admin={admin} />
        </div>
      </main>
    </div>
  );
}
