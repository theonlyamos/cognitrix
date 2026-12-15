import { memo, useRef, useState, type ComponentProps, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import { defaultUrlTransform, type Components, type UrlTransform } from 'react-markdown';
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

/** Keep a file link's URL for the link component, which shows it as a path
 * (the default empties it, so it opened the chat page itself). Every other
 * URL, images' included, goes through react-markdown's usual filter. */
const urlTransform: UrlTransform = (url, key, node) =>
  key === 'href' && node.tagName === 'a' && localFilePath(url) ? url : defaultUrlTransform(url);

/** A file on the agent's computer: the browser can't open it, so show the path and copy it on click.
 * "Copied" shows only once the copy worked; otherwise the full path appears to select by hand. */
function FilePathLink({ path, children }: { path: string; children?: ReactNode }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const copy = async () => {
    try {
      if (!navigator.clipboard?.writeText) throw new Error('no clipboard');
      await navigator.clipboard.writeText(path);
      setState('copied');
      setTimeout(() => setState('idle'), 1200);
    } catch {
      setState('failed');
    }
  };
  return (
    <>
      <button
        type="button"
        title={path}
        onClick={() => void copy()}
        className="inline cursor-copy rounded bg-panel px-1 font-mono text-[0.9em] text-accent-ink hover:brightness-110"
      >
        {children}
      </button>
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

const remarkPlugins = [remarkGfm];
const rehypePlugins: ComponentProps<typeof ReactMarkdown>['rehypePlugins'] = [
  [rehypeHighlight, { detect: true, ignoreMissing: true }],
];

// Remembered by its text: formatting is the costly part of a chat row, and a
// row is drawn again for reasons that leave its words alone (the chat turning
// busy, a new message below it). A 600-message chat used to format every
// reply again, about a second, each time a message was sent.
const MarkdownMessage = memo(function MarkdownMessage({ content }: { content: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={remarkPlugins}
      rehypePlugins={rehypePlugins}
      components={mdComponents}
      urlTransform={urlTransform}
    >
      {content}
    </ReactMarkdown>
  );
});

export default MarkdownMessage;
