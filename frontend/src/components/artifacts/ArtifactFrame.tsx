import { useEffect, useRef } from 'react';
import { errorMessage } from '@/lib/api';
import { useTheme } from '@/context/ThemeContext';
import { bridgeCall, frameSrc, previewMayCall, type CommentAnchor, type PagePower } from '@/lib/artifactPages';
import { tr } from '@/lib/i18n';

export interface FramePin {
  id: string; n: number; x: number; y: number; title: string; active: boolean;
  /** The words it was pinned to, and whether it was left on another version (it then follows those words). */
  text?: string; moved?: boolean;
}

interface ArtifactFrameProps {
  /** "/api/v1/artifact-frame/..." from the API. */
  url: string;
  title: string;
  /** Signed-in viewers: the page id its window.cognitrix calls go to. */
  pageId?: string;
  /** Powers the viewer allowed. Calls outside it are refused here and on the server. */
  allowed?: PagePower[];
  /** A small preview: the page may read its data, but nothing it calls can change anything. */
  previewOnly?: boolean;
  pins?: FramePin[];
  /** True while the next click on the page places a comment. */
  picking?: boolean;
  onPicked?: (anchor: CommentAnchor) => void;
  onPin?: (id: string) => void;
  className?: string;
}

interface FrameMessage {
  cognitrix?: number;
  type?: string;
  id?: string;
  kind?: string;
  payload?: Record<string, unknown>;
  anchor?: CommentAnchor;
}

export const ARTIFACT_THEME_TOKENS = [
  '--bg',
  '--panel',
  '--panel-2',
  '--line',
  '--fg',
  '--fg-dim',
  '--accent',
  '--on-accent',
  '--accent-ink',
  '--focus',
  '--danger',
  '--danger-ink',
  '--ok',
  '--ok-ink',
  '--warn',
  '--on-warn',
  '--warn-ink',
  '--info',
  '--info-ink',
  '--violet',
  '--violet-ink',
  '--chart-1',
  '--chart-2',
  '--chart-3',
  '--chart-4',
  '--chart-5',
  '--font-ui',
  '--font-code',
] as const;

function readThemeTokens(): Record<string, string> {
  const tokens: Record<string, string> = {};
  if (typeof window === 'undefined' || typeof document === 'undefined') return tokens;
  const computed = window.getComputedStyle(document.documentElement);
  for (const name of ARTIFACT_THEME_TOKENS) {
    let value = computed.getPropertyValue(name).trim();
    if (!value && name === '--ok-ink') {
      value = computed.getPropertyValue('--ok').trim();
    }
    tokens[name] = value;
  }
  return tokens;
}

function readReduceMotion(): boolean {
  if (typeof document !== 'undefined' && document.documentElement.classList.contains('reduce-motion')) {
    return true;
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }
  return false;
}

function themePayload(theme: 'light' | 'dark'): Record<string, unknown> {
  return {
    type: 'theme',
    theme,
    tokens: readThemeTokens(),
    reduceMotion: readReduceMotion(),
  };
}

function saveFile(filename: string, content: string, mime: string) {
  const blob = new Blob([content], { type: mime || 'text/plain' });
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = filename.replace(/[\\/:*?"<>|]/g, '_').slice(0, 120) || 'download.txt';
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(href), 1000);
}

/** One version of an artifact page, in a sandboxed iframe. The page has no
 *  access to this window; what it asks for arrives as messages handled here. */
export function ArtifactFrame({ url, title, pageId, allowed = [], previewOnly = false, pins, picking = false, onPicked, onPin, className }: ArtifactFrameProps) {
  const ref = useRef<HTMLIFrameElement>(null);
  const { theme } = useTheme();
  const live = useRef({ pageId, allowed, previewOnly, pins, picking, onPicked, onPin, theme });
  live.current = { pageId, allowed, previewOnly, pins, picking, onPicked, onPin, theme };

  const post = (message: Record<string, unknown>) => {
    // The frame's origin is opaque (sandboxed), so there is no origin to name.
    ref.current?.contentWindow?.postMessage({ cognitrix: 1, ...message }, '*');
  };

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const frameWindow = ref.current?.contentWindow;
      if (!frameWindow || event.source !== frameWindow) return;
      if (typeof event.data !== 'object' || event.data === null) return;
      const message = event.data as FrameMessage;
      if (!message.cognitrix) return;
      const now = live.current;
      if (message.type === 'ready') {
        post({ type: 'pins', pins: now.pins || [] });
        post({ type: 'pick', on: now.picking });
        post(themePayload(now.theme));
      } else if (message.type === 'picked' && typeof message.anchor === 'object' && message.anchor !== null) {
        now.onPicked?.(message.anchor);
      } else if (message.type === 'pin' && typeof message.id === 'string' && message.id.length > 0) {
        now.onPin?.(message.id);
      } else if (
        message.type === 'call'
        && typeof message.id === 'string'
        && message.id.length > 0
        && typeof message.kind === 'string'
        && message.kind.length > 0
      ) {
        const { id, kind } = message;
        const payload =
          typeof message.payload === 'object' && message.payload !== null && !Array.isArray(message.payload)
            ? message.payload
            : {};
        const power = kind.split('.')[0] as PagePower;
        const answer = (value: unknown, error?: string) => post({ type: 'result', id, value, error });
        if (!now.allowed.includes(power) || (now.previewOnly && !previewMayCall(kind))) {
          answer(null, now.pageId ? tr('ui.artifacts.artifactFrame.notAllowedTheViewerHas', { power }) : tr('ui.artifacts.artifactFrame.signInToCognitrixTo'));
        } else if (kind === 'download') {
          saveFile(String(payload.filename || ''), String(payload.content ?? ''), String(payload.mime || ''));
          answer(true);
        } else if (now.pageId) {
          bridgeCall(now.pageId, kind, payload).then((value) => answer(value), (e) => answer(null, errorMessage(e, tr('ui.artifacts.artifactFrame.thatDidNotWork'))));
        } else {
          answer(null, tr('ui.artifacts.artifactFrame.signInToCognitrixTo'));
        }
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, []);

  useEffect(() => { post({ type: 'pins', pins: pins || [] }); }, [pins]);
  useEffect(() => { post({ type: 'pick', on: picking }); }, [picking]);
  useEffect(() => { post(themePayload(theme)); }, [theme]);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const syncTheme = () => {
      post(themePayload(live.current.theme));
    };
    const observer = typeof MutationObserver !== 'undefined'
      ? new MutationObserver(() => {
          syncTheme();
        })
      : null;
    observer?.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['class', 'style'],
    });
    const mq = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-reduced-motion: reduce)')
      : null;
    mq?.addEventListener?.('change', syncTheme);
    return () => {
      observer?.disconnect();
      mq?.removeEventListener?.('change', syncTheme);
    };
  }, []);

  return (
    <iframe
      ref={ref}
      key={url}
      src={frameSrc(url)}
      title={title}
      // The server also sends this as a CSP sandbox, which is what counts;
      // the attribute covers a proxy that strips the header.
      sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox allow-modals allow-forms"
      referrerPolicy="no-referrer"
      style={{ colorScheme: theme === 'dark' ? 'dark' : 'light' }}
      className={className ?? 'h-full w-full border-0 bg-panel'}
    />
  );
}
