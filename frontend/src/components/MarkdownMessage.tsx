import { useRef, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import { defaultUrlTransform, type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import { tr } from '@/lib/i18n';
import { localFilePath } from '@/lib/localFilePath';

// Fenced code block with a hover copy button. Reads the rendered text from the
// DOM so it works regardless of the syntax-highlight token spans inside.
function CodeBlock({ children }: { children?: ReactNode }) {
  const ref = useRef<HTMLPreElement>(null);
  const [copied, setCopied] = useState(false);
  const copy = () => {
    const text = ref.current?.innerText ?? '';
    void navigator.clipboard?.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1200);
  };
  return (
    <div className="md-code">
      <button type="button" className="md-copy" onClick={copy}>{copied ? tr('ui.markdownMessage.copied') : tr('ui.markdownMessage.copy')}</button>
      <pre ref={ref}>{children}</pre>
    </div>
  );
}

/** Keep file links so they can be shown as paths (the default empties them, which
 * made them open the chat page itself); everything else as react-markdown does. */
function urlTransform(url: string): string {
  return localFilePath(url) ? url : defaultUrlTransform(url);
}

/** A file on the agent's computer: the browser can't open it, so show the path and copy it on click. */
function FilePathLink({ path, children }: { path: string; children?: ReactNode }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      title={copied ? tr('ui.markdownMessage.copied') : path}
      onClick={() => {
        void navigator.clipboard?.writeText(path);
        setCopied(true);
        setTimeout(() => setCopied(false), 1200);
      }}
      className="inline cursor-copy rounded bg-panel px-1 font-mono text-[0.9em] text-accent-ink hover:brightness-110"
    >
      {children}
    </button>
  );
}

// Route internal links (/tasks/… — multi-step replies carry a run link) through
// the SPA router; open external links in a new tab safely.
const mdComponents: Components = {
  a({ href, children }) {
    const path = localFilePath(href);
    if (path) return <FilePathLink path={path}>{children}</FilePathLink>;
    if (href && href.startsWith('/')) {
      return <Link to={href} className="text-accent-ink underline underline-offset-2 hover:brightness-110">{children}</Link>;
    }
    return (
      <a href={href} target="_blank" rel="noreferrer nofollow" className="text-accent-ink underline underline-offset-2 hover:brightness-110">
        {children}
      </a>
    );
  },
  pre({ children }) {
    return <CodeBlock>{children}</CodeBlock>;
  },
};

export default function MarkdownMessage({ content }: { content: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      rehypePlugins={[[rehypeHighlight, { detect: true, ignoreMissing: true }]]}
      components={mdComponents}
      urlTransform={urlTransform}
    >
      {content}
    </ReactMarkdown>
  );
}
