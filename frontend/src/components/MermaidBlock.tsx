import { useEffect, useRef, useState } from 'react';
import mermaid from 'mermaid';
import { tr } from '@/lib/i18n';
import { DEFAULT_FONT_UI } from '@/lib/theme/themes';

let nextRenderSeq = 0;
let renderQueue: Promise<void> = Promise.resolve();

function enqueueMermaid<T>(fn: () => Promise<T>): Promise<T> {
  const next = renderQueue.then(fn, fn);
  renderQueue = next.then(
    () => undefined,
    () => undefined,
  );
  return next;
}

const XLINK_NS = 'http://www.w3.org/1999/xlink';

function classifySvgHref(raw: string): 'hash' | 'external' | 'disallow' {
  const trimmed = raw.trim();
  if (!trimmed) return 'disallow';
  if (trimmed.startsWith('#')) return 'hash';
  try {
    const proto = new URL(trimmed).protocol.toLowerCase();
    if (proto === 'http:' || proto === 'https:' || proto === 'mailto:') {
      return 'external';
    }
  } catch {
    return 'disallow';
  }
  return 'disallow';
}

function sanitizeSvgLinks(container: Element) {
  for (const anchor of container.querySelectorAll('a')) {
    const hrefAttr = anchor.getAttribute('href');
    const xlinkAttr = anchor.getAttributeNS(XLINK_NS, 'href') ?? anchor.getAttribute('xlink:href');
    const present = [hrefAttr, xlinkAttr].filter((v): v is string => v !== null);
    if (present.length === 0) {
      anchor.removeAttribute('target');
      anchor.removeAttribute('rel');
      continue;
    }

    const verdicts = present.map(classifySvgHref);
    if (verdicts.includes('disallow')) {
      anchor.removeAttribute('href');
      anchor.removeAttributeNS(XLINK_NS, 'href');
      anchor.removeAttribute('xlink:href');
      anchor.removeAttribute('target');
      anchor.removeAttribute('rel');
      continue;
    }

    if (verdicts.includes('external')) {
      anchor.setAttribute('target', '_blank');
      anchor.setAttribute('rel', 'noreferrer nofollow');
    }
  }
}

function getThemeSignature(): string {
  const root = document.documentElement;
  const isDark = root.classList.contains('dark');
  const styles = getComputedStyle(root);
  const cssVar = (name: string) => styles.getPropertyValue(name).trim();
  return [
    isDark ? '1' : '0',
    cssVar('--panel'),
    cssVar('--panel-2'),
    cssVar('--fg'),
    cssVar('--fg-dim'),
    cssVar('--accent'),
    cssVar('--accent-ink'),
    cssVar('--line'),
    cssVar('--font-ui'),
  ].join('|');
}

function buildMermaidConfig() {
  const root = document.documentElement;
  const isDark = root.classList.contains('dark');
  const styles = getComputedStyle(root);
  const cssVar = (name: string, fallback: string) => {
    const val = styles.getPropertyValue(name).trim();
    return val || fallback;
  };

  const panel = cssVar('--panel', isDark ? '#141619' : '#ffffff');
  const panel2 = cssVar('--panel-2', isDark ? '#1c1f23' : '#eeeee9');
  const fg = cssVar('--fg', isDark ? '#f4f4f2' : '#16181a');
  const fgDim = cssVar('--fg-dim', isDark ? '#8b8f8b' : '#5a5f5c');
  const accentInk = cssVar('--accent-ink', isDark ? '#c6f24e' : '#4e6b00');
  const line = cssVar('--line', isDark ? 'rgba(255,255,255,.09)' : 'rgba(0,0,0,.11)');
  const fontFamily = cssVar('--font-ui', DEFAULT_FONT_UI);

  return {
    startOnLoad: false,
    securityLevel: 'strict' as const,
    secure: [
      'secure',
      'securityLevel',
      'startOnLoad',
      'maxTextSize',
      'maxEdges',
      'suppressErrorRendering',
      'themeCSS',
      'theme',
      'themeVariables',
      'fontFamily',
      'htmlLabels',
    ],
    maxTextSize: 50_000,
    maxEdges: 500,
    suppressErrorRendering: true,
    theme: 'base' as const,
    fontFamily,
    themeVariables: {
      darkMode: isDark,
      background: panel,
      primaryColor: panel2,
      primaryTextColor: fg,
      primaryBorderColor: accentInk,
      lineColor: fgDim,
      secondaryColor: panel,
      secondaryTextColor: fg,
      secondaryBorderColor: line,
      tertiaryColor: panel2,
      tertiaryTextColor: fg,
      tertiaryBorderColor: line,
      textColor: fg,
      mainBkg: panel2,
      nodeBorder: accentInk,
      nodeTextColor: fg,
      clusterBkg: panel,
      clusterBorder: fgDim,
      edgeLabelBackground: panel,
      titleColor: fg,
      noteBkgColor: panel,
      noteTextColor: fg,
      noteBorderColor: accentInk,
      actorBkg: panel2,
      actorBorder: accentInk,
      actorTextColor: fg,
      actorLineColor: fgDim,
      signalColor: fg,
      signalTextColor: fg,
      labelBoxBkgColor: panel,
      labelBoxBorderColor: fgDim,
      labelTextColor: fg,
      loopTextColor: fg,
      activationBkgColor: panel,
      activationBorderColor: accentInk,
      fontFamily,
    },
  };
}

export interface MermaidBlockProps {
  source: string;
}

const DEBOUNCE_MS = 200;

export default function MermaidBlock({ source }: MermaidBlockProps) {
  const [svg, setSvg] = useState<string | null>(null);
  const [phase, setPhase] = useState<'loading' | 'rendered' | 'error'>('loading');
  const [viewMode, setViewMode] = useState<'diagram' | 'source'>('diagram');
  const [copied, setCopied] = useState(false);
  const [themeEpoch, setThemeEpoch] = useState(0);

  const renderSeqRef = useRef(0);
  const lastSourceRef = useRef<string | null>(null);
  const lastThemeSigRef = useRef<string | null>(null);
  const svgRef = useRef<HTMLDivElement>(null);
  const bindFunctionsRef = useRef<((element: Element) => void) | undefined>(undefined);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout>>();

  useEffect(() => () => clearTimeout(copyTimerRef.current), []);

  useEffect(() => {
    if (typeof MutationObserver === 'undefined') return;
    const root = document.documentElement;
    lastThemeSigRef.current = getThemeSignature();
    const observer = new MutationObserver(() => {
      const nextSig = getThemeSignature();
      if (nextSig !== lastThemeSigRef.current) {
        lastThemeSigRef.current = nextSig;
        setThemeEpoch((n) => n + 1);
      }
    });
    observer.observe(root, { attributes: true, attributeFilter: ['class', 'style'] });
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const trimmed = source.trim();
    const seq = ++renderSeqRef.current;
    const sourceChanged = lastSourceRef.current !== source;

    if (!trimmed) {
      lastSourceRef.current = source;
      bindFunctionsRef.current = undefined;
      setSvg(null);
      setPhase('loading');
      return;
    }

    if (sourceChanged) {
      setPhase('loading');
    }

    let cancelled = false;
    const delay = sourceChanged ? DEBOUNCE_MS : 0;

    const timer = setTimeout(() => {
      lastSourceRef.current = source;
      void enqueueMermaid(async () => {
        if (cancelled || seq !== renderSeqRef.current) return;
        const renderId = `cognitrix-mermaid-${++nextRenderSeq}`;
        try {
          mermaid.initialize(buildMermaidConfig());
          await mermaid.parse(trimmed);
          if (cancelled || seq !== renderSeqRef.current) {
            document.getElementById(`d${renderId}`)?.remove();
            document.getElementById(renderId)?.remove();
            return;
          }

          const result = await mermaid.render(renderId, trimmed);
          if (cancelled || seq !== renderSeqRef.current) {
            document.getElementById(`d${renderId}`)?.remove();
            document.getElementById(renderId)?.remove();
            return;
          }

          bindFunctionsRef.current = result.bindFunctions;
          setSvg(result.svg);
          setPhase('rendered');
        } catch {
          document.getElementById(`d${renderId}`)?.remove();
          document.getElementById(renderId)?.remove();
          if (cancelled || seq !== renderSeqRef.current) return;

          bindFunctionsRef.current = undefined;
          setSvg(null);
          setPhase('error');
        }
      });
    }, delay);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [source, themeEpoch]);

  const showingDiagram = Boolean(svg) && viewMode === 'diagram' && phase !== 'error';
  const canToggle = Boolean(svg) && phase !== 'error';

  useEffect(() => {
    if (showingDiagram && svg && svgRef.current) {
      bindFunctionsRef.current?.(svgRef.current);
      sanitizeSvgLinks(svgRef.current);
    }
  }, [showingDiagram, svg]);

  const copySource = async () => {
    try {
      if (!navigator.clipboard?.writeText) return;
      await navigator.clipboard.writeText(source);
      setCopied(true);
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopied(false), 1200);
    } catch {
      // Clipboard unavailable or rejected: leave copied unchanged.
    }
  };

  return (
    <div className="md-mermaid">
      <div className="md-mermaid-toolbar" role="group" aria-label={tr('ui.mermaid.controlsLabel')}>
        {canToggle && (
          <>
            <button
              type="button"
              className="md-mermaid-btn"
              aria-pressed={viewMode === 'diagram'}
              onClick={() => setViewMode('diagram')}
            >
              {tr('ui.mermaid.diagram')}
            </button>
            <button
              type="button"
              className="md-mermaid-btn"
              aria-pressed={viewMode === 'source'}
              onClick={() => setViewMode('source')}
            >
              {tr('ui.mermaid.source')}
            </button>
          </>
        )}
        <button type="button" className="md-mermaid-btn" onClick={() => void copySource()}>
          {copied ? tr('ui.mermaid.copied') : tr('ui.mermaid.copy')}
        </button>
      </div>
      {showingDiagram ? (
        <div
          ref={svgRef}
          className="md-mermaid-viewport"
          role="region"
          aria-label={tr('ui.mermaid.diagramLabel')}
          dangerouslySetInnerHTML={{ __html: svg ?? '' }}
        />
      ) : (
        <pre>
          <code className="language-mermaid">{source}</code>
        </pre>
      )}
      {phase === 'error' && (
        <div className="md-mermaid-status" role="status">
          {tr('ui.mermaid.invalidSyntax')}
        </div>
      )}
    </div>
  );
}
