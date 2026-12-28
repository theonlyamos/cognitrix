import { lazy, Suspense } from 'react';
import { ArtifactPreview } from '@/components/ArtifactPreview';
import { InfoCard } from '@/components/cards/InfoCard';
import { FileCards } from '@/components/files/FileCards';
import { FilesShelf } from '@/components/files/FilesShelf';
import { MemoryNotice } from '@/components/MemoryNotice';
import { ThemeNotice } from '@/components/ThemeNotice';
import { SignInNeededNotice, signInNeeded } from '@/components/SafetyNotices';
import type { TranscriptEntry } from '@/lib/transcript';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const MarkdownMessage = lazy(() => import('@/components/MarkdownMessage'));

// Wide enough for real agent names ("BACKEND ENGINEER"); Home's chat keeps its
// own narrower YOU/AGENT gutter.
const ROW = 'grid grid-cols-1 gap-2 border-b border-line px-4 py-3 sm:grid-cols-[96px_1fr] sm:gap-4';
const GUTTER = 'pt-0.5 font-mono text-[11px] tracking-[0.06em] break-words';

const speaker = (name?: string) => (name ? name.toUpperCase() : 'AGENT');

/** The model's reasoning (<think> blocks) is not part of what it said. */
const said = (text: string) =>
  text.replace(/<think>[\s\S]*?<\/think>/g, '').replace(/<think>[\s\S]*$/, '').trim();

const isImageGenerationTool = (name: string) => (
  name.replace(/_/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase() === 'generate image'
);

/** Renders a parsed session transcript (chat turns, tool activity, timing
 * rows). Shared by task run history and live monitoring. */
export function TranscriptView({ entries, live }: { entries: TranscriptEntry[]; live?: boolean }) {
  return (
    <div role="log" aria-live="polite" aria-relevant="additions text">
      {entries.map((e, i) => {
        switch (e.kind) {
          case 'user':
          case 'assistant': {
            const isUser = e.kind === 'user';
            const content = isUser || e.plain ? e.content : said(e.content);
            if (!isUser && !content && !e.live && !e.filesMade?.length) return null;
            return (
              <div key={i} className={ROW}>
                <div
                  className={cn(GUTTER, isUser ? 'text-accent-ink' : 'text-fg-dim')}
                  title={isUser ? undefined : speaker(e.kind === 'assistant' ? e.name : undefined)}
                >
                  {isUser ? tr('ui.transcriptView.you') : speaker(e.name)}
                </div>
                <div className="min-w-0">
                  {isUser ? (
                    <div className="whitespace-pre-wrap break-words leading-relaxed">{content}</div>
                  ) : e.live ? (
                    <div className="whitespace-pre-wrap break-words leading-relaxed">
                      {content}
                      <span className="caret" />
                    </div>
                  ) : (
                    <div className="md break-words">
                      <Suspense fallback={
                        <div className="whitespace-pre-wrap break-words leading-relaxed">{content}</div>
                      }>
                        <MarkdownMessage content={content} />
                      </Suspense>
                    </div>
                  )}
                  {e.kind === 'assistant' && !!e.filesMade?.length && (
                    <div className="mt-3 space-y-2.5">
                      <FileCards files={e.filesMade.filter((f) => f.shown && !f.shared)} />
                      <FilesShelf files={e.filesMade.filter((f) => !f.shown)} />
                    </div>
                  )}
                </div>
              </div>
            );
          }
          case 'tool_calls':
            return (
              <div key={i} className={ROW}>
                <div className={cn(GUTTER, 'text-fg-dim')}>{speaker(e.name)}</div>
                <div className="min-w-0 space-y-1.5">
                  {(e.plain ? e.content.trim() : said(e.content)) && (
                    <div className="whitespace-pre-wrap break-words leading-relaxed">{e.plain ? e.content.trim() : said(e.content)}</div>
                  )}
                  {e.tools.map((tool, toolIndex) => (
                    <div key={tool.id || toolIndex} className="space-y-2">
                      <details
                        className="w-full max-w-2xl font-mono text-[11px]"
                        open={isImageGenerationTool(tool.name)}
                      >
                        <summary className={cn(
                          'inline-flex min-h-11 cursor-pointer items-center gap-1.5 sm:min-h-0',
                          tool.status === 'error' ? 'text-danger-ink' : 'text-accent-ink',
                        )}>
                          {tool.status === 'running' ? (
                            <span className="think-bars"><i /><i /><i /></span>
                          ) : tool.status === 'error' ? (
                            <span aria-hidden>✕</span>
                          ) : tool.status === 'done' ? (
                            <span className="text-ok" aria-hidden>✓</span>
                          ) : (
                            <span className="text-fg-dim" aria-hidden>·</span>
                          )}
                          {(tool.status === 'done' || tool.status === 'error') && (
                            <span className="sr-only">{tool.status === 'error' ? tr('ui.transcriptView.error') : tr('ui.transcriptView.done')}</span>
                          )}
                          <span>{tool.name.replace(/_/g, ' ')}</span>
                          {tool.status === 'running' && <span className="text-fg-dim">{tr('ui.transcriptView.running')}</span>}
                        </summary>
                        <div className="mt-1 space-y-2 rounded border border-line bg-panel-2 p-2">
                          {tool.args && tool.args !== '{}' && (
                            <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words text-fg-dim">{tool.args}</pre>
                          )}
                          {tool.status !== 'running' && (
                            <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words text-fg-dim">
                              {tool.result || '(no output)'}
                            </pre>
                          )}
                        </div>
                      </details>
                      {tool.status !== 'running' && signInNeeded(tool.result) && (
                        <SignInNeededNotice app={signInNeeded(tool.result)!} />
                      )}
                      {tool.status === 'done' && <MemoryNotice toolName={tool.name} result={tool.result} />}
                      {tool.status !== 'running' && <ThemeNotice toolName={tool.name} result={tool.result} />}
                      {tool.artifacts?.map((artifact) => (
                        <ArtifactPreview key={artifact.id} artifact={artifact} />
                      ))}
                      {tool.status === 'done' && tool.card && (
                        <InfoCard key={tool.card.id || tool.id || toolIndex} card={tool.card} />
                      )}
                      {tool.status === 'done' && !!tool.files?.length && <FileCards files={tool.files} caption={tool.files[0].caption} />}
                    </div>
                  ))}
                </div>
              </div>
            );
          case 'tool_result':
            return (
              <div key={i} className={ROW}>
                <div className={cn(GUTTER, 'text-fg-dim')}>{tr('ui.transcriptView.tool')}</div>
                <details className="min-w-0 font-mono text-[11px]">
                  <summary className="cursor-pointer truncate text-fg-dim">{(e.content.split('\n')[0] || 'result').slice(0, 120)}</summary>
                  <pre className="mt-1 max-h-64 overflow-y-auto overflow-x-auto whitespace-pre-wrap break-words rounded border border-line bg-panel-2 p-2 text-fg-dim">{e.content}</pre>
                </details>
              </div>
            );
          case 'timing':
            return (
              <div key={i} className="border-b border-line px-4 py-1.5 font-mono text-[10.5px] text-fg-dim">
                <span className="opacity-70">{e.label}</span>
                {e.tokens && <span className="opacity-70"> · {e.tokens}</span>}
              </div>
            );
          case 'summary':
            return (
              <div key={i} className="border-b border-line px-4 py-3 font-mono text-[12px] text-fg-dim">
                <span className="text-accent-ink">[history compacted]</span>{' '}
                <span className="whitespace-pre-wrap break-words">{e.content}</span>
              </div>
            );
          case 'image':
            return (
              <div key={i} className="border-b border-line px-4 py-3">
                <ArtifactPreview artifact={e.artifact} />
              </div>
            );
          case 'system':
          default:
            return (
              <div key={i} className="whitespace-pre-wrap break-words border-b border-line px-4 py-3 font-mono text-[12px] text-fg-dim">
                {e.content}
              </div>
            );
        }
      })}
      {live && (
        <div className="flex items-center gap-2.5 px-4 py-3 font-mono text-[12px] text-fg-dim">
          <span className="think-bars"><i /><i /><i /><i /></span>
          {tr('ui.transcriptView.working')}
        </div>
      )}
    </div>
  );
}
