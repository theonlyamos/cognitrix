import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Check, Copy, FileCode } from 'lucide-react';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface CardCodeProps {
  code: string;
  language?: string;
  filename?: string;
  highlightLines?: number[];
  showLineNumbers?: boolean;
  copyable?: boolean;
}

const KEYWORDS = new Set([
  'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'def', 'default',
  'delete', 'elif', 'else', 'enum', 'export', 'extends', 'false', 'finally', 'fn', 'for', 'from',
  'func', 'function', 'if', 'impl', 'import', 'in', 'interface', 'let', 'match', 'mut', 'new',
  'nil', 'none', 'None', 'null', 'package', 'pass', 'private', 'pub', 'public', 'raise', 'return',
  'select', 'self', 'struct', 'super', 'switch', 'this', 'throw', 'trait', 'true', 'True', 'False',
  'try', 'type', 'typeof', 'undefined', 'use', 'var', 'void', 'where', 'while', 'with', 'yield',
  'SELECT', 'FROM', 'WHERE', 'INSERT', 'INTO', 'UPDATE', 'DELETE', 'JOIN', 'LEFT', 'RIGHT', 'ORDER', 'BY', 'GROUP', 'LIMIT', 'AS', 'AND', 'OR', 'NOT',
]);

const HASH_COMMENT_LANGUAGES = new Set([
  'py', 'python', 'sh', 'bash', 'zsh', 'shell', 'yaml', 'yml', 'toml',
  'rb', 'ruby', 'perl', 'r', 'dockerfile', 'makefile', 'ini', 'conf', 'env',
]);

const TOKEN_SLASH_RE =
  /(\/\/.*$|\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;

const TOKEN_HASH_RE =
  /(#.*$|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;

const PLAIN_LANGUAGES = new Set(['text', 'txt', 'plain', 'plaintext']);

function tokenizeLine(line: string, language?: string): ReactNode {
  const lang = language?.toLowerCase();
  if (!lang || PLAIN_LANGUAGES.has(lang)) {
    return line || ' ';
  }
  const tokenRe = HASH_COMMENT_LANGUAGES.has(lang) ? TOKEN_HASH_RE : TOKEN_SLASH_RE;
  const nodes: ReactNode[] = [];
  let lastIndex = 0;
  tokenRe.lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = tokenRe.exec(line)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(line.slice(lastIndex, match.index));
    }
    const token = match[0];
    let cls: string | null = null;
    if (token.startsWith('//') || token.startsWith('#') || token.startsWith('/*')) {
      cls = 'hljs-comment';
    } else if (token.startsWith('"') || token.startsWith("'") || token.startsWith('`')) {
      cls = 'hljs-string';
    } else if (/^\d/.test(token)) {
      cls = 'hljs-number';
    } else if (KEYWORDS.has(token)) {
      cls = 'hljs-keyword';
    }

    if (cls) {
      nodes.push(
        <span key={key++} className={cls}>
          {token}
        </span>,
      );
    } else {
      nodes.push(token);
    }
    lastIndex = match.index + token.length;
  }

  if (lastIndex < line.length) {
    nodes.push(line.slice(lastIndex));
  }
  return nodes.length > 0 ? nodes : ' ';
}

function fallbackCopyText(text: string): boolean {
  if (typeof document === 'undefined' || !document.body) return false;
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  textarea.style.pointerEvents = 'none';
  document.body.appendChild(textarea);
  textarea.select();
  let ok = false;
  try {
    ok = typeof document.execCommand === 'function' && document.execCommand('copy');
  } catch {
    ok = false;
  } finally {
    document.body.removeChild(textarea);
  }
  return ok;
}

export function CardCode({
  code,
  language,
  filename,
  highlightLines,
  showLineNumbers = true,
  copyable = true,
}: CardCodeProps) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout>>();

  useEffect(() => () => clearTimeout(timerRef.current), []);

  const lines = useMemo(() => {
    const normalized = code.replace(/\r\n/g, '\n');
    const trimmed = normalized.endsWith('\n') && normalized.length > 1 ? normalized.slice(0, -1) : normalized;
    return trimmed.split('\n');
  }, [code]);

  const highlighted = useMemo(() => new Set(highlightLines ?? []), [highlightLines]);

  const handleCopy = async () => {
    setCopyError(false);
    let ok = false;
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(code);
        ok = true;
      } catch {
        ok = fallbackCopyText(code);
      }
    } else {
      ok = fallbackCopyText(code);
    }
    if (ok) {
      setCopied(true);
      clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 1500);
    } else {
      setCopied(false);
      setCopyError(true);
    }
  };

  const showHeader = Boolean(filename || language || copyable);

  return (
    <div className="overflow-hidden rounded-md border border-line bg-panel-2 text-fg">
      {showHeader && (
        <div className="flex items-center gap-2 border-b border-line bg-panel px-3 py-1.5">
          {filename && (
            <span className="inline-flex min-w-0 items-center gap-1.5 font-mono text-[12px] font-medium text-fg">
              <FileCode className="h-3.5 w-3.5 flex-none text-fg-dim" aria-hidden="true" />
              <span className="truncate">{filename}</span>
            </span>
          )}
          {language && (
            <span className="rounded border border-line bg-panel-2 px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-[0.08em] text-fg-dim">
              {language}
            </span>
          )}
          {copyable && (
            <button
              type="button"
              onClick={() => void handleCopy()}
              aria-label={copied ? tr('ui.cards.primitives.cardCode.copiedCode') : tr('ui.cards.primitives.cardCode.copyCode')}
              className="ml-auto inline-flex min-h-11 min-w-11 items-center justify-center gap-1.5 rounded border border-line bg-panel-2 px-2 py-1 font-mono text-[11px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg motion-reduce:transition-none md:min-h-7 md:min-w-0"
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />
                  <span className="text-[var(--ok-ink,var(--ok))]">{tr('ui.cards.primitives.cardCode.copied')}</span>
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{tr('ui.cards.primitives.cardCode.copy')}</span>
                </>
              )}
            </button>
          )}
          <span role="status" aria-live="polite" className="sr-only">
            {copied ? tr('ui.cards.primitives.cardCode.codeCopiedToClipboard') : copyError ? tr('ui.cards.primitives.cardCode.couldNotCopyCodeTo') : ''}
          </span>
        </div>
      )}
      {copyError && (
        <div
          role="status"
          aria-live="polite"
          className="border-b border-line bg-panel px-3 py-1 font-mono text-[11px] text-danger-ink"
        >
          {tr('ui.cards.primitives.cardCode.couldNotCopyCodeTo')}
        </div>
      )}

      <div className="md overflow-x-auto">
        <pre className="m-0 py-2.5 font-mono text-[12.5px] leading-[1.6]">
          <code className={cn('hljs block min-w-max', language && `language-${language}`)}>
            {lines.map((line, i) => {
              const lineNumber = i + 1;
              const isHighlighted = highlighted.has(lineNumber);
              return (
                <div
                  key={lineNumber}
                  data-line-number={lineNumber}
                  data-highlighted={isHighlighted ? 'true' : undefined}
                  className={cn(
                    'flex px-3',
                    isHighlighted && 'border-l-2 border-accent bg-accent/15 pl-[10px]',
                  )}
                >
                  {isHighlighted && <span className="sr-only">{tr('ui.cards.primitives.cardCode.highlightedLine')}{' '}</span>}
                  {showLineNumbers && (
                    <span
                      aria-hidden="true"
                      className="mr-4 inline-block w-8 flex-none select-none text-right tabular-nums text-fg-dim"
                    >
                      {lineNumber}
                    </span>
                  )}
                  <span className="flex-1 whitespace-pre">{tokenizeLine(line, language)}</span>
                </div>
              );
            })}
          </code>
        </pre>
      </div>
    </div>
  );
}
