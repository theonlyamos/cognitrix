import { useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { Plus } from 'lucide-react';
import { AgentEmailCard } from '@/components/AgentEmailCard';
import { ChatChannelsCard } from '@/components/ChatChannelsCard';
import { CredentialsCard } from '@/components/CredentialsCard';
import { ConnectionsList } from '@/components/connections/ConnectionsList';
import { AppSettings } from '@/components/settings/AppSettings';
import { primaryButtonClass } from '@/components/settings/ui';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

type TabId = 'apps' | 'sign-ins' | 'chat' | 'email';

// Links from elsewhere in the app (and old bookmarks) name a tab by its anchor.
const TAB_OF_HASH: Record<string, TabId> = {
  'mcp-servers': 'apps',
  'app-setup': 'apps',
  'saved-sign-ins': 'sign-ins',
  'chat-apps': 'chat',
  'agent-email': 'email',
};
const HASH_OF_TAB: Record<TabId, string> = { apps: '', 'sign-ins': 'saved-sign-ins', chat: 'chat-apps', email: 'agent-email' };

const TABS: { id: TabId; label: string }[] = [
  { id: 'apps', get label() { return tr('ui.connections.connectionsSettings.appsAndServers'); } },
  { id: 'sign-ins', get label() { return tr('ui.connections.connectionsSettings.savedSignIns'); } },
  { id: 'chat', get label() { return tr('ui.connections.connectionsSettings.chatApps'); } },
  { id: 'email', get label() { return tr('ui.connections.connectionsSettings.agentEmail'); } },
];

export interface ConnectionsSettingsProps {
  embedded?: boolean;
  initialAnchor?: string;
}

/** Settings › Connections: the apps and MCP servers agents can use, then the
 *  saved sign-ins, chat apps and agent email, each on its own tab. */
export function ConnectionsSettings({ embedded = false, initialAnchor }: ConnectionsSettingsProps = {}) {
  const location = useLocation();
  const navigate = useNavigate();
  const [addSignal, setAddSignal] = useState(0);
  const resolvedAnchorTab: TabId = TAB_OF_HASH[(initialAnchor ?? '').replace(/^#/, '')] ?? 'apps';
  const [localTab, setLocalTab] = useState<TabId>(resolvedAnchorTab);

  useEffect(() => {
    if (!embedded) return;
    setLocalTab(resolvedAnchorTab);
  }, [embedded, resolvedAnchorTab]);

  const tab = embedded ? localTab : (TAB_OF_HASH[location.hash.slice(1)] ?? 'apps');

  const pick = (id: TabId) => {
    if (embedded) {
      setLocalTab(id);
      return;
    }
    const hash = HASH_OF_TAB[id];
    navigate({ pathname: location.pathname, hash: hash ? `#${hash}` : '' }, { replace: true });
  };

  return (
    <>
      <header className="mb-4 flex flex-wrap items-start gap-x-4 gap-y-3">
        <div className="min-w-0 flex-1 basis-[260px]">
          <h2 className="text-[17px] font-semibold">{tr('ui.connections.connectionsSettings.connections')}</h2>
          <p className="mt-1 max-w-[62ch] text-[13px] leading-relaxed text-fg-dim">
            {tr('ui.connections.connectionsSettings.appsAndMcpServersYour')}
          </p>
        </div>
        {tab === 'apps' && (
          <button type="button" onClick={() => setAddSignal((n) => n + 1)} className={cn(primaryButtonClass, 'gap-1.5')}>
            <Plus size={15} aria-hidden />{tr('ui.connections.connectionsSettings.addServer')}
          </button>
        )}
      </header>

      <div role="tablist" aria-label={tr('ui.connections.connectionsSettings.connections')} className="mb-4 flex gap-5 overflow-x-auto border-b border-line">
        {TABS.map((t) => (
          <button key={t.id} type="button" role="tab" id={`connections-tab-${t.id}`} aria-selected={tab === t.id} aria-controls={`connections-panel-${t.id}`}
            onClick={() => pick(t.id)}
            className={cn('-mb-px flex-none whitespace-nowrap border-b-2 pb-2 pt-1 text-[13.5px]',
              tab === t.id ? 'border-accent-ink font-medium text-fg' : 'border-transparent text-fg-dim hover:text-fg')}>
            {t.label}
          </button>
        ))}
      </div>

      <div role="tabpanel" id={`connections-panel-${tab}`} aria-labelledby={`connections-tab-${tab}`}>
        {tab === 'apps' && (
          <div id="mcp-servers" className="scroll-mt-4">
            <ConnectionsList addSignal={addSignal} />
          </div>
        )}
        {tab === 'sign-ins' && (
          <div id="saved-sign-ins" className="scroll-mt-4 rounded-[12px] border border-line bg-panel p-3.5">
            <CredentialsCard />
          </div>
        )}
        {tab === 'chat' && (
          <div id="chat-apps" className="scroll-mt-4">
            <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.connections.connectionsSettings.chatWithYourAgentsFrom')}</p>
            <ChatChannelsCard />
          </div>
        )}
        {tab === 'email' && (
          <div id="agent-email" className="scroll-mt-4">
            <p className="mb-2 text-[12.5px] leading-snug text-fg-dim">{tr('ui.connections.connectionsSettings.giveEachAgentItsOwn')}</p>
            <AgentEmailCard />
          </div>
        )}
      </div>
      {tab === 'apps' && <AppSettings page="apps" />}
    </>
  );
}
