import { Component, Fragment, Suspense, lazy, type ErrorInfo, type ReactNode } from 'react';
import { AlertCircle, FileText, Loader2 } from 'lucide-react';
import { useStage } from '@/context/StageContext';
import { stageTargetKey, type StageTarget } from '@/lib/stage';
import { tr } from '@/lib/i18n';

const ArtifactViewer = lazy(() =>
  import('@/components/artifacts/ArtifactViewer').then((m) => ({ default: m.ArtifactViewer })),
);
const FileViewer = lazy(() =>
  import('@/components/files/FileViewer').then((m) => ({ default: m.FileViewer })),
);
const AppViewPanel = lazy(() =>
  import('@/components/appviews/AppViewPanel').then((m) => ({ default: m.AppViewPanel })),
);
const ComputerPanel = lazy(() =>
  import('@/components/ComputerPanel').then((m) => ({ default: m.ComputerPanel })),
);
const InteractiveStageView = lazy(() =>
  import('@/components/stage/InteractiveStageView').then((m) => ({ default: m.InteractiveStageView })),
);

const Settings = lazy(() => import('@/pages/Settings'));
const TaskDetail = lazy(() => import('@/pages/TaskDetail'));
const Tasks = lazy(() => import('@/pages/Tasks'));
const Swarms = lazy(() => import('@/pages/Swarms'));
const ProjectDetail = lazy(() => import('@/pages/ProjectDetail'));
const Projects = lazy(() => import('@/pages/Projects'));
const Inbox = lazy(() => import('@/pages/Inbox'));
const AgentDetail = lazy(() => import('@/pages/AgentDetail'));
const Agents = lazy(() => import('@/pages/Agents'));
const AppDetail = lazy(() => import('@/pages/AppDetail'));
const Apps = lazy(() => import('@/pages/Apps'));
const Meetings = lazy(() => import('@/pages/Meetings'));
const Board = lazy(() => import('@/pages/Board'));
const ArenaMatch = lazy(() => import('@/pages/ArenaMatch'));
const Arena = lazy(() => import('@/pages/Arena'));

// i18n-ignore
const ITEM_UNAVAILABLE_TEXT = 'This item is no longer available';
// i18n-ignore
const CLOSE_STAGE_LABEL = 'Close Stage';
// i18n-ignore
const NO_FILE_SELECTED_TEXT = 'No file selected';
// i18n-ignore
const NO_CHANGES_AVAILABLE_TEXT = 'No file changes available in this view';
// i18n-ignore
const NO_INSPECTOR_AVAILABLE_TEXT = 'Inspector is only available inside an active chat';

export interface StageHostProps {
  /** Optional target override for tests or isolated previews. */
  target?: StageTarget;
}

interface StageErrorBoundaryProps {
  resetKey: string;
  onClose: () => void;
  children: ReactNode;
}

interface StageErrorBoundaryState {
  hasError: boolean;
  retryNonce: number;
}

class StageErrorBoundary extends Component<StageErrorBoundaryProps, StageErrorBoundaryState> {
  state: StageErrorBoundaryState = {
    hasError: false,
    retryNonce: 0,
  };

  static getDerivedStateFromError(): Partial<StageErrorBoundaryState> {
    return { hasError: true };
  }

  componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // Recovery UI is shown to the user; avoid crashing the surrounding shell.
  }

  componentDidUpdate(prevProps: StageErrorBoundaryProps): void {
    if (prevProps.resetKey !== this.props.resetKey && this.state.hasError) {
      this.setState({ hasError: false, retryNonce: 0 });
    }
  }

  private handleRetry = (): void => {
    this.setState((prev) => ({
      hasError: false,
      retryNonce: prev.retryNonce + 1,
    }));
  };

  render(): ReactNode {
    if (this.state.hasError) {
      return (
        <div
          role="alert"
          className="flex h-full min-h-[240px] items-center justify-center p-6"
        >
          <div className="w-full max-w-sm rounded-xl border border-line bg-panel-2 p-5 text-center shadow-panel">
            <span className="mx-auto mb-3 grid h-10 w-10 place-items-center rounded-full bg-danger/15 text-danger-ink">
              <AlertCircle size={18} aria-hidden="true" />
            </span>
            <p className="text-[14px] font-medium text-fg">{ITEM_UNAVAILABLE_TEXT}</p>
            <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
              <button
                type="button"
                onClick={this.handleRetry}
                className="inline-flex min-h-9 items-center justify-center rounded-md bg-accent px-3.5 py-1.5 text-[12.5px] font-medium text-accent-foreground transition-opacity hover:opacity-90"
              >
                {tr('ui.artifacts.retry')}
              </button>
              <button
                type="button"
                onClick={this.props.onClose}
                className="inline-flex min-h-9 items-center justify-center rounded-md border border-line bg-panel px-3.5 py-1.5 text-[12.5px] font-medium text-fg-dim transition-colors hover:border-fg-dim hover:text-fg"
              >
                {CLOSE_STAGE_LABEL}
              </button>
            </div>
          </div>
        </div>
      );
    }

    return <Fragment key={this.state.retryNonce}>{this.props.children}</Fragment>;
  }
}

function StageLoadingFallback() {
  return (
    <div
      role="status"
      aria-live="polite"
      className="flex h-full min-h-[200px] items-center justify-center gap-2 p-6 text-[13px] text-fg-dim"
    >
      <Loader2 size={16} className="animate-spin text-accent-ink" aria-hidden="true" />
      <span>{tr('ui.settings.loading')}</span>
    </div>
  );
}

function StageEmptyCard({ message }: { message: string }) {
  return (
    <div className="flex h-full min-h-[200px] items-center justify-center p-6">
      <div className="w-full max-w-sm rounded-xl border border-line bg-panel-2 p-5 text-center">
        <span className="mx-auto mb-2.5 grid h-10 w-10 place-items-center rounded-full border border-line bg-panel text-fg-dim">
          <FileText size={18} aria-hidden="true" />
        </span>
        <p className="text-[13px] text-fg-dim">{message}</p>
      </div>
    </div>
  );
}

export function StageHost({ target: targetOverride }: StageHostProps = {}) {
  const { activeTarget, chatSlots, closeStage, closeTab, tabs } = useStage();
  const target = targetOverride ?? activeTarget;

  if (!target) return null;

  const targetKey = stageTargetKey(target);
  const handleClose = () => closeStage();
  const handleGone = () => {
    if (tabs.some((tab) => tab.key === targetKey)) {
      closeTab(targetKey);
    } else {
      closeStage();
    }
  };

  const renderContent = (): ReactNode => {
    switch (target.kind) {
      case 'artifact': {
        const custom = chatSlots?.renderArtifact?.(target);
        if (custom != null) return custom;
        return (
          <ArtifactViewer
            pageId={target.id}
            variant="panel"
            initialThread={target.threadId ?? null}
            onClose={handleClose}
            onGone={handleGone}
          />
        );
      }

      case 'hosted_app': {
        if (target.source === 'mcp_view' && target.id) {
          const custom = chatSlots?.renderAppView?.(target);
          if (custom != null) return custom;
          return (
            <AppViewPanel
              viewId={target.id}
              onClose={handleClose}
              onSendMessage={chatSlots?.onSendMessage}
              onGone={handleGone}
            />
          );
        }
        return target.id ? <AppDetail embedded appId={target.id} /> : <Apps embedded initialTab={target.tab} />;
      }

      case 'computer': {
        const custom = chatSlots?.renderComputer?.(target);
        if (custom != null) return custom;
        const agents = (chatSlots?.agents ?? []).map((agent) => ({
          id: agent.id,
          name: agent.name ?? agent.id,
        }));
        return (
          <ComputerPanel
            agents={agents}
            focusAgentId={chatSlots?.agentId ?? ''}
            requestedDesktop={target.desktop ?? null}
            takeOverRequest={
              target.desktop && target.takeOverAt !== undefined
                ? { desktop: target.desktop, at: target.takeOverAt }
                : null
            }
            onClose={handleClose}
          />
        );
      }

      case 'settings':
        return (
          <Settings
            embedded
            initialSection={target.section}
            anchor={target.anchor}
            highlightKeys={target.highlightKeys}
          />
        );

      case 'task':
        return target.id ? (
          <TaskDetail embedded taskId={target.id} runId={target.runId} />
        ) : (
          <Tasks embedded initialFilter={target.filter} />
        );

      case 'swarm':
        return <Swarms embedded swarmId={target.id} workerName={target.workerName} />;

      case 'project':
        return target.id ? (
          <ProjectDetail embedded projectId={target.id} initialTab={target.tab} />
        ) : (
          <Projects embedded />
        );

      case 'inbox':
        return <Inbox embedded initialTab={target.tab} itemId={target.itemId} />;

      case 'usage':
        return <Settings embedded initialSection="usage" anchor={target.focus} />;

      case 'connections': {
        const anchor =
          target.subtab === 'channels'
            ? 'chat-apps'
            : target.subtab === 'email'
              ? 'agent-email'
              : target.subtab === 'signins'
                ? 'saved-sign-ins'
                : target.subtab === 'mcp'
                  ? 'mcp-servers'
                  : undefined;
        return <Settings embedded initialSection="apps" anchor={anchor} />;
      }

      case 'agent':
        return target.id ? (
          <AgentDetail embedded agentId={target.id} initialTab={target.tab} />
        ) : (
          <Agents embedded />
        );

      case 'meeting':
        return <Meetings embedded meetingId={target.id} callId={target.callId} />;

      case 'board':
        return <Board embedded boardKey={target.boardKey} postId={target.postId} />;

      case 'arena':
        return target.id ? <ArenaMatch embedded matchId={target.id} /> : <Arena embedded />;

      case 'files': {
        if (target.mode === 'file') {
          const custom = chatSlots?.renderFile?.(target);
          if (custom != null) return custom;
          if (target.fileId) {
            return (
              <FileViewer
                fileId={target.fileId}
                onClose={handleClose}
                onQuote={
                  chatSlots?.onQuoteFromFile
                    ? (quote) =>
                        chatSlots.onQuoteFromFile?.(quote, {
                          id: target.fileId,
                          path: target.path,
                        })
                    : undefined
                }
              />
            );
          }
          return <StageEmptyCard message={NO_FILE_SELECTED_TEXT} />;
        }

        if (target.mode === 'changes') {
          const custom = chatSlots?.renderChanges?.(target);
          if (custom != null) return custom;
          return <StageEmptyCard message={NO_CHANGES_AVAILABLE_TEXT} />;
        }

        const custom = chatSlots?.renderInspector?.(target);
        if (custom != null) return custom;
        return <StageEmptyCard message={NO_INSPECTOR_AVAILABLE_TEXT} />;
      }

      case 'interactive':
        return <InteractiveStageView key={targetKey} target={target} onClose={handleClose} />;
    }
  };

  return (
    <StageErrorBoundary resetKey={targetKey} onClose={handleClose}>
      <Suspense fallback={<StageLoadingFallback />}>{renderContent()}</Suspense>
    </StageErrorBoundary>
  );
}

export default StageHost;
