import { Children, Component, createContext, isValidElement, lazy, memo, Suspense, useContext, useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from 'react';
import { Check, Copy } from 'lucide-react';
import { Link } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import { defaultUrlTransform, type Components, type UrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import { tr } from '@/lib/i18n';
import { localFilePath } from '@/lib/localFilePath';

const MermaidBlock = lazy(() => import('./MermaidBlock'));

/** A setTimeout that is cancelled on unmount and when re-armed. */
function useResetTimer() {
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);
  return (fn: () => void, ms: number) => {
    clearTimeout(timer.current);
    timer.current = setTimeout(fn, ms);
  };
}

function extractText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractText).join('');
  if (isValidElement<{ children?: ReactNode }>(node)) return extractText(node.props.children);
  return '';
}

function extractMermaidSource(children: ReactNode): string | null {
  for (const child of Children.toArray(children)) {
    if (!isValidElement<{ className?: unknown; children?: ReactNode }>(child)) continue;
    const className = typeof child.props?.className === 'string' ? child.props.className : '';
    if (className.split(/\s+/).some((token) => token.toLowerCase() === 'language-mermaid')) {
      return extractText(child.props.children).replace(/\n$/, '');
    }
  }
  return null;
}

class MermaidErrorBoundary extends Component<
  { source: string; fallback: ReactNode; children: ReactNode },
  { hasError: boolean }
> {
  state = { hasError: false };

  static getDerivedStateFromError(): { hasError: boolean } {
    return { hasError: true };
  }

  componentDidUpdate(prevProps: { source: string }) {
    if (this.state.hasError && prevProps.source !== this.props.source) {
      this.setState({ hasError: false });
    }
  }

  render() {
    if (this.state.hasError) return this.props.fallback;
    return this.props.children;
  }
}

// Fenced code block with a hover copy button. Reads the rendered text from the
// DOM so it works regardless of the syntax-highlight token spans inside.
function CodeBlock({ children }: { children?: ReactNode }) {
  const ref = useRef<HTMLPreElement>(null);
  const [copied, setCopied] = useState(false);
  const later = useResetTimer();
  const copy = () => {
    const text = ref.current?.innerText ?? '';
    void navigator.clipboard?.writeText(text);
    setCopied(true);
    later(() => setCopied(false), 1200);
  };
  return (
    <div className="md-code">
      <button type="button" className="md-copy" onClick={copy}>{copied ? tr('ui.markdownMessage.copied') : tr('ui.markdownMessage.copy')}</button>
      <pre ref={ref}>{children}</pre>
    </div>
  );
}

function PreBlock({ children }: { children?: ReactNode }) {
  const mermaidSource = extractMermaidSource(children);
  if (mermaidSource !== null) {
    const fallback = <CodeBlock>{children}</CodeBlock>;
    return (
      <MermaidErrorBoundary source={mermaidSource} fallback={fallback}>
        <Suspense fallback={fallback}>
          <MermaidBlock source={mermaidSource} />
        </Suspense>
      </MermaidErrorBoundary>
    );
  }
  return <CodeBlock>{children}</CodeBlock>;
}

/** Keep a file link's URL for the link component, which shows it as a path
 * (the default empties it, so it opened the chat page itself). Every other
 * URL, images' included, goes through react-markdown's usual filter. */
const urlTransform: UrlTransform = (url, key, node) =>
  key === 'href' && node.tagName === 'a' && localFilePath(url) ? url : defaultUrlTransform(url);

interface FileLinkContextValue {
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
}

const FileLinkContext = createContext<FileLinkContextValue>({});

/** A file on the agent's computer: opens its diff when changed in this chat (with
 * a secondary copy button), otherwise shows the path and copies it on click.
 * "Copied" shows only once the copy worked; otherwise the full path appears to select by hand. */
function FilePathLink({ path, children }: { path: string; children?: ReactNode }) {
  const { canOpenFile, onOpenFile } = useContext(FileLinkContext);
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const openable = Boolean(onOpenFile && canOpenFile?.(path));
  const later = useResetTimer();
  const copy = async () => {
    try {
      if (!navigator.clipboard?.writeText) throw new Error('no clipboard');
      await navigator.clipboard.writeText(path);
      setState('copied');
      later(() => setState('idle'), 1200);
    } catch {
      setState('failed');
    }
  };
  return (
    <>
      {openable ? (
        <span className="inline-flex items-baseline gap-0.5 align-baseline">
          <button
            type="button"
            title={tr('ui.markdownMessage.openDiffPath', { path })}
            onClick={() => onOpenFile?.(path)}
            className="inline cursor-pointer rounded bg-panel px-1 font-mono text-[0.9em] text-accent-ink underline decoration-accent-ink/40 underline-offset-2 hover:brightness-110"
          >
            {children}
          </button>
          <button
            type="button"
            aria-label={tr('ui.markdownMessage.copyPath', { path })}
            title={tr('ui.markdownMessage.copyPath', { path })}
            onClick={() => void copy()}
            className="inline-flex cursor-copy items-center rounded px-1 py-0.5 text-[0.75em] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
          >
            {state === 'copied' ? <Check className="h-3 w-3 text-accent-ink" aria-hidden="true" /> : <Copy className="h-3 w-3" aria-hidden="true" />}
          </button>
        </span>
      ) : (
        <button
          type="button"
          title={path}
          onClick={() => void copy()}
          className="inline cursor-copy rounded bg-panel px-1 font-mono text-[0.9em] text-accent-ink hover:brightness-110"
        >
          {children}
        </button>
      )}
      <span role="status" className={state === 'copied' ? 'ml-1 text-[0.85em] text-fg-dim' : 'sr-only'}>
        {state === 'copied' ? tr('ui.markdownMessage.copied') : ''}
      </span>
      {state === 'failed' && (
        <span className="ml-1 text-[0.85em] text-fg-dim">
          {tr('ui.markdownMessage.copyFailed')}{' '}
          <code className="select-all break-all">{path}</code>
        </span>
      )}
    </>
  );
}

/** A relative or POSIX path link (`src/app.ts`, `/repo/src/app.ts#L3`), decoded,
 * or null for URLs with a scheme and bare #/? links. */
function plainPathLink(href: string | undefined): string | null {
  if (!href || /^[a-z][a-z0-9+.-]*:/i.test(href) || /^[#?]/.test(href) || href.startsWith('//')) return null;
  try { return decodeURIComponent(href); } catch { return href; }
}

// Route internal links (/tasks/… — multi-step replies carry a run link) through
// the SPA router; open external links in a new tab safely. A relative or POSIX
// path that matches a file changed in this chat opens its diff instead.
function MarkdownLink({ href, children }: { href?: string; children?: ReactNode }) {
  const { canOpenFile, onOpenFile } = useContext(FileLinkContext);
  const path = localFilePath(href);
  if (path) return <FilePathLink path={path}>{children}</FilePathLink>;
  const plain = onOpenFile && canOpenFile ? plainPathLink(href) : null;
  if (plain && canOpenFile?.(plain)) return <FilePathLink path={plain}>{children}</FilePathLink>;
  if (href && href.startsWith('/')) {
    return <Link to={href} className="text-accent-ink underline underline-offset-2 hover:brightness-110">{children}</Link>;
  }
  return (
    <a href={href} target="_blank" rel="noreferrer nofollow" className="text-accent-ink underline underline-offset-2 hover:brightness-110">
      {children}
    </a>
  );
}

const mdComponents: Components = {
  a({ href, children }) {
    return <MarkdownLink href={href}>{children}</MarkdownLink>;
  },
  pre({ children }) {
    return <PreBlock>{children}</PreBlock>;
  },
};

export interface MarkdownMessageProps {
  content: string;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
}

const remarkPlugins = [remarkGfm];
const rehypePlugins: ComponentProps<typeof ReactMarkdown>['rehypePlugins'] = [
  [rehypeHighlight, { detect: true, ignoreMissing: true, plainText: ['mermaid', 'Mermaid', 'MERMAID'] }],
];

// Remembered by its text and file-link handlers: formatting is the costly part
// of a chat row, and a row is drawn again for reasons that leave its words
// alone (the chat turning busy, a new message below it). A 600-message chat
// used to format every reply again, about a second, each time a message was sent.
const MarkdownMessage = memo(function MarkdownMessage({ content, canOpenFile, onOpenFile }: MarkdownMessageProps) {
  const fileLinks = useMemo(() => ({ canOpenFile, onOpenFile }), [canOpenFile, onOpenFile]);
  return (
    <FileLinkContext.Provider value={fileLinks}>
      <ReactMarkdown
        remarkPlugins={remarkPlugins}
        rehypePlugins={rehypePlugins}
        components={mdComponents}
        urlTransform={urlTransform}
      >
        {content}
      </ReactMarkdown>
    </FileLinkContext.Provider>
  );
});

export default MarkdownMessage;
