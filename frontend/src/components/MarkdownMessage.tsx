import { Children, Component, createContext, isValidElement, lazy, memo, Suspense, useContext, useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from 'react';
import { Check, Copy, Image as ImageIcon } from 'lucide-react';
import { Link } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import { defaultUrlTransform, type Components, type UrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import { fetchExternalImageBlobUrl } from '@/lib/externalImage';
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

const SAFE_DATA_IMAGE_RE = /^data:image\/(png|jpeg|gif|webp);base64,/i;
const MAX_DATA_IMAGE_LENGTH = 1_000_000;

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

function isSafeInlineImageSrc(src: string): boolean {
  if (!src || hasControlChars(src)) return false;
  if (src.startsWith('/') && !src.startsWith('//') && !src.startsWith('/\\')) return true;
  if (/^blob:/i.test(src) && src.length > 5) return true;
  if (SAFE_DATA_IMAGE_RE.test(src) && src.length <= MAX_DATA_IMAGE_LENGTH) return true;
  return false;
}

function parseExternalImageSrc(src: string): { url: string; hostname: string } | null {
  if (!src || !/^https?:\/\//i.test(src) || hasControlChars(src)) return null;
  try {
    const parsed = new URL(src);
    if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.hostname) {
      return { url: parsed.href, hostname: parsed.hostname };
    }
  } catch {
    return null;
  }
  return null;
}

function stripControlChars(value: string): string {
  let out = '';
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code > 0x1f && code !== 0x7f) out += value[i];
  }
  return out;
}

function isUnsafeHref(url: string): boolean {
  const clean = stripControlChars(url).trim();
  if (!clean) return true;
  if (clean.startsWith('//') || clean.startsWith('/\\') || clean.startsWith('\\')) return true;
  if (/^(javascript|vbscript|data):/i.test(clean)) return true;
  return false;
}

/** Keep a file link's URL for the link component, which shows it as a path
 * (the default empties it, so it opened the chat page itself). Images keep
 * only safe inline sources or external http(s) URLs (which render as
 * click-to-load placeholders); unsafe schemes and protocol-relative links are stripped. */
const urlTransform: UrlTransform = (url, key, node) => {
  if (key === 'href' && node.tagName === 'a') {
    if (localFilePath(url)) return url;
    if (isUnsafeHref(url)) return '';
    const transformed = defaultUrlTransform(url);
    return isUnsafeHref(transformed) ? '' : transformed;
  }
  if (key === 'src' && node.tagName === 'img') {
    const trimmed = url.trim();
    if (isSafeInlineImageSrc(trimmed)) return trimmed;
    const external = parseExternalImageSrc(trimmed);
    if (external) return external.url;
    return '';
  }
  return defaultUrlTransform(url);
};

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
  const safeHref = href && !isUnsafeHref(href) ? href.trim() : '';
  if (!safeHref) {
    return <span>{children}</span>;
  }
  if (safeHref.startsWith('/') && !safeHref.startsWith('//') && !safeHref.startsWith('/\\')) {
    return <Link to={safeHref} className="text-accent-ink underline underline-offset-2 hover:brightness-110">{children}</Link>;
  }
  return (
    <a href={safeHref} target="_blank" rel="noopener noreferrer nofollow" className="text-accent-ink underline underline-offset-2 hover:brightness-110">
      {children}
    </a>
  );
}

function MarkdownImage({ src, alt, title }: { src?: string; alt?: string; title?: string }) {
  const trimmed = (src ?? '').trim();
  const safeInline = isSafeInlineImageSrc(trimmed);
  const external = safeInline ? null : parseExternalImageSrc(trimmed);
  const externalUrl = external?.url ?? null;

  const [imgState, setImgState] = useState<{
    url: string;
    phase: 'loading' | 'loaded' | 'failed';
    blobUrl: string | null;
  } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const blobUrlRef = useRef<string | null>(null);

  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    if (blobUrlRef.current) {
      URL.revokeObjectURL(blobUrlRef.current);
      blobUrlRef.current = null;
    }
    setImgState(null);
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = null;
      }
    };
  }, [externalUrl]);

  if (safeInline) {
    return (
      <img
        src={trimmed}
        alt={alt ?? ''}
        title={title}
        loading="lazy"
        referrerPolicy="no-referrer"
        className="my-2 max-w-full rounded-lg"
      />
    );
  }

  if (external) {
    const activeState = imgState && imgState.url === external.url ? imgState : null;
    const loadPhase = activeState?.phase ?? 'idle';
    const blobUrl = activeState?.phase === 'loaded' ? activeState.blobUrl : null;

    const handleLoad = async () => {
      if (loadPhase === 'loading') return;
      const targetUrl = external.url;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      setImgState({ url: targetUrl, phase: 'loading', blobUrl: null });
      try {
        const nextUrl = await fetchExternalImageBlobUrl(targetUrl, controller.signal);
        if (controller.signal.aborted) {
          URL.revokeObjectURL(nextUrl);
          return;
        }
        if (blobUrlRef.current) {
          URL.revokeObjectURL(blobUrlRef.current);
        }
        blobUrlRef.current = nextUrl;
        setImgState({ url: targetUrl, phase: 'loaded', blobUrl: nextUrl });
      } catch {
        if (controller.signal.aborted) return;
        if (blobUrlRef.current) {
          URL.revokeObjectURL(blobUrlRef.current);
          blobUrlRef.current = null;
        }
        setImgState({ url: targetUrl, phase: 'failed', blobUrl: null });
      }
    };

    if (loadPhase === 'loaded' && blobUrl) {
      return (
        <span className="my-1.5 inline-flex max-w-full flex-col gap-1 align-middle">
          <img
            src={blobUrl}
            alt={alt ?? ''}
            title={title}
            loading="lazy"
            referrerPolicy="no-referrer"
            onError={() => {
              if (blobUrlRef.current) {
                URL.revokeObjectURL(blobUrlRef.current);
                blobUrlRef.current = null;
              }
              setImgState({ url: external.url, phase: 'failed', blobUrl: null });
            }}
            className="max-w-full rounded-lg"
          />
        </span>
      );
    }

    if (loadPhase === 'failed') {
      return (
        <span className="my-1.5 inline-flex max-w-full flex-col gap-1 align-middle">
          <span className="inline-flex flex-wrap items-center gap-2 rounded-lg border border-line bg-panel px-2.5 py-1.5 text-[12px] text-fg-dim">
            <ImageIcon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>
              {alt ? `${alt} — ` : ''}
              {tr('ui.markdownMessage.couldNotLoadInlineMay')}
            </span>
            <a
              href={external.url}
              target="_blank"
              rel="noopener noreferrer nofollow"
              className="text-accent-ink underline underline-offset-2 hover:brightness-110"
            >
              {tr('ui.markdownMessage.openImage')}
            </a>
          </span>
        </span>
      );
    }

    return (
      <span
        data-external-image=""
        className="my-1.5 inline-flex max-w-full flex-wrap items-center gap-2 rounded-lg border border-line bg-panel px-2.5 py-1.5 text-[12px] text-fg-dim align-middle"
      >
        <ImageIcon className="h-3.5 w-3.5 shrink-0 text-fg-dim" aria-hidden="true" />
        <span className="min-w-0 truncate text-fg">{alt || tr('ui.markdownMessage.externalImage')}</span>
        <span className="font-mono text-[11px] text-fg-dim">{external.hostname}</span>
        <button
          type="button"
          disabled={loadPhase === 'loading'}
          onClick={() => void handleLoad()}
          className="cursor-pointer rounded border border-line bg-panel-2 px-2 py-0.5 text-[11px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent-ink disabled:cursor-wait disabled:opacity-60"
        >
          {tr('ui.markdownMessage.loadInline')}
        </button>
        <a
          href={external.url}
          target="_blank"
          rel="noopener noreferrer nofollow"
          className="text-[11px] text-accent-ink underline underline-offset-2 hover:brightness-110"
        >
          {tr('ui.markdownMessage.openImage')}
        </a>
      </span>
    );
  }

  return alt ? <span className="text-fg-dim">{alt}</span> : null;
}

const mdComponents: Components = {
  a({ href, children }) {
    return <MarkdownLink href={href}>{children}</MarkdownLink>;
  },
  img({ src, alt, title }) {
    return <MarkdownImage src={src} alt={alt} title={title} />;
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
