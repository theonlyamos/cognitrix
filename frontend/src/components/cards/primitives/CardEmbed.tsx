import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppWindow, FileText, Loader2 } from 'lucide-react';
import { useOptionalTheme } from '@/context/ThemeContext';
import { useReducedMotion } from '@/hooks/useReducedMotion';
import { PRESETS, themeVariables, type Appearance } from '@/lib/theme/themes';
import { themeFor } from '@/lib/theme/store';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

export interface CardEmbedProps {
  title: string;
  html: string;
  fallback: string;
  height?: number;
  streaming?: boolean;
}

const MIN_EMBED_HEIGHT = 120;
const MAX_EMBED_HEIGHT = 560;
const DEFAULT_EMBED_HEIGHT = 320;

export const CARD_EMBED_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'";

const EXPORTED_CSS_TOKENS = [
  '--bg', '--bg-rgb', '--panel', '--panel-rgb', '--panel-2', '--panel-2-rgb', '--line',
  '--fg', '--fg-rgb', '--fg-dim', '--fg-dim-rgb',
  '--accent', '--accent-rgb', '--on-accent', '--on-accent-rgb', '--accent-ink', '--accent-ink-rgb', '--focus',
  '--danger', '--danger-rgb', '--danger-ink', '--danger-ink-rgb',
  '--ok', '--ok-rgb', '--ok-ink', '--ok-ink-rgb',
  '--warn', '--warn-rgb', '--on-warn', '--on-warn-rgb', '--warn-ink', '--warn-ink-rgb',
  '--info', '--info-rgb', '--info-ink', '--info-ink-rgb',
  '--violet', '--violet-rgb', '--violet-ink', '--violet-ink-rgb',
  '--syn-num', '--syn-alt',
  '--chart-1', '--chart-2', '--chart-3', '--chart-4', '--chart-5',
  '--font-ui', '--font-code', '--r1', '--r2',
] as const;

function clampEmbedHeight(height?: number): number {
  if (typeof height !== 'number' || !Number.isFinite(height)) return DEFAULT_EMBED_HEIGHT;
  return Math.min(MAX_EMBED_HEIGHT, Math.max(MIN_EMBED_HEIGHT, Math.round(height)));
}

function collectResolvedTokens(
  fallbackVars: Record<string, string>,
): Record<string, string> {
  const tokens: Record<string, string> = { ...fallbackVars };
  if (typeof window !== 'undefined' && typeof document !== 'undefined') {
    const computed = window.getComputedStyle(document.documentElement);
    for (const name of EXPORTED_CSS_TOKENS) {
      const value = computed.getPropertyValue(name).trim();
      if (value) tokens[name] = value;
    }
  }
  return tokens;
}

function buildSrcDoc(html: string): string {
  const themeBridgeScript = `(function(){
  var TOKEN_NAME_RE=/^--[a-z0-9-]+$/;
  var UNSAFE_VAL_RE=/[;{}\\\\\\r\\n]|url\\s*\\(/i;
  function applyTheme(d){
    if(!d||d.cognitrix!==1||d.type!=='theme')return;
    var root=document.documentElement;
    var dark=d.theme==='dark';
    root.classList.toggle('dark',dark);
    root.style.colorScheme=dark?'dark':'light';
    root.classList.toggle('reduce-motion',Boolean(d.reduceMotion));
    if(d.tokens&&typeof d.tokens==='object'){
      var keys=Object.keys(d.tokens);
      for(var i=0;i<keys.length;i++){
        var k=keys[i];
        var v=d.tokens[k];
        if(TOKEN_NAME_RE.test(k)&&typeof v==='string'&&v.length<=256&&!UNSAFE_VAL_RE.test(v)){
          root.style.setProperty(k,v);
        }
      }
    }
    try{window.dispatchEvent(new CustomEvent('cognitrix:theme',{detail:d}));}catch(_){}
  }
  window.addEventListener('message',function(e){if(!e||e.source!==window.parent)return;applyTheme(e.data);});
  try{window.parent.postMessage({cognitrix:1,type:'ready'},'*');}catch(_){}
})();`;

  return [
    '<!doctype html>',
    '<html>',
    '<head>',
    '<meta charset="utf-8">',
    `<meta http-equiv="Content-Security-Policy" content="${CARD_EMBED_CSP}">`,
    '<style>',
    'html,body{margin:0;padding:0;background:var(--panel);color:var(--fg);font-family:var(--font-ui,system-ui,sans-serif);}',
    'html.reduce-motion *,html.reduce-motion ::before,html.reduce-motion ::after{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important;}',
    '@media (prefers-reduced-motion:reduce){*,::before,::after{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important;}}',
    '</style>',
    `<script>${themeBridgeScript}</script>`,
    '</head>',
    `<body>${html}</body>`,
    '</html>',
  ].join('\n');
}

export function CardEmbed({
  title,
  html,
  fallback,
  height,
  streaming = false,
}: CardEmbedProps) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const readyHandledRef = useRef(false);
  const [showFallback, setShowFallback] = useState(false);
  const themeCtx = useOptionalTheme();
  const osReducedMotion = useReducedMotion();

  const appearance: Appearance =
    themeCtx?.preview?.appearance ??
    themeCtx?.theme ??
    (typeof document !== 'undefined' && document.documentElement.classList.contains('dark') ? 'dark' : 'light');

  const reduceMotion =
    osReducedMotion ||
    (typeof document !== 'undefined' && document.documentElement.classList.contains('reduce-motion'));

  const clampedHeight = clampEmbedHeight(height);
  const doc = useMemo(() => buildSrcDoc(html), [html]);

  const fallbackVars = useMemo(() => {
    const activeTheme = themeCtx?.preview
      ? themeCtx.preview.theme
      : themeCtx?.selection
        ? themeFor(themeCtx.selection, appearance)
        : PRESETS[0];
    return themeVariables(activeTheme, appearance);
  }, [themeCtx?.preview, themeCtx?.selection, appearance]);

  const sendTheme = useCallback(() => {
    const win = iframeRef.current?.contentWindow;
    if (!win) return;
    const tokens = collectResolvedTokens(fallbackVars);
    win.postMessage(
      {
        cognitrix: 1,
        type: 'theme',
        theme: appearance,
        tokens,
        reduceMotion,
      },
      '*',
    );
  }, [appearance, fallbackVars, reduceMotion]);

  useEffect(() => {
    readyHandledRef.current = false;
  }, [doc, streaming, showFallback]);

  useEffect(() => {
    if (streaming || showFallback) return undefined;
    sendTheme();
    const onMessage = (event: MessageEvent) => {
      if (readyHandledRef.current) return;
      if (!iframeRef.current || event.source !== iframeRef.current.contentWindow) return;
      const msg = event.data as { cognitrix?: number; type?: string } | null;
      if (msg?.cognitrix === 1 && msg.type === 'ready') {
        readyHandledRef.current = true;
        sendTheme();
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [streaming, showFallback, sendTheme]);

  return (
    <div className="overflow-hidden rounded-md border border-line bg-panel text-fg">
      <div className="flex items-center gap-2 border-b border-line bg-panel-2/60 px-3 py-1.5">
        <AppWindow className="h-3.5 w-3.5 flex-none text-fg-dim" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-fg">{title}</span>
        <button
          type="button"
          onClick={() => setShowFallback((prev) => !prev)}
          className="inline-flex min-h-11 items-center gap-1.5 rounded border border-line bg-panel px-2 py-1 font-mono text-[11px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg motion-reduce:transition-none md:min-h-7"
        >
          {showFallback ? (
            <>
              <AppWindow className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tr('ui.cards.primitives.cardEmbed.interactive')}</span>
            </>
          ) : (
            <>
              <FileText className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{tr('ui.cards.primitives.cardEmbed.fallback')}</span>
            </>
          )}
        </button>
      </div>

      {showFallback ? (
        <div
          data-testid="embed-fallback"
          className="overflow-auto bg-panel p-3.5 text-[13px] leading-relaxed text-fg whitespace-pre-wrap"
        >
          {fallback}
        </div>
      ) : streaming ? (
        <div
          role="status"
          aria-live="polite"
          data-testid="embed-streaming"
          style={{ height: `${clampedHeight}px` }}
          className="flex flex-col items-center justify-center gap-2 bg-panel-2/40 px-4 text-center text-[12.5px] text-fg-dim"
        >
          <Loader2 className="h-4 w-4 animate-spin text-accent-ink motion-reduce:animate-none" aria-hidden="true" />
          <span>{tr('ui.cards.primitives.cardEmbed.preparingInteractiveView')}</span>
        </div>
      ) : (
        <iframe
          ref={iframeRef}
          sandbox="allow-scripts"
          srcDoc={doc}
          title={title}
          referrerPolicy="no-referrer"
          onLoad={sendTheme}
          style={{ height: `${clampedHeight}px` }}
          className={cn('block w-full border-0 bg-panel')}
        />
      )}
    </div>
  );
}
