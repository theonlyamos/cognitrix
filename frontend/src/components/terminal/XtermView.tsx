import { useEffect, useImperativeHandle, useRef, forwardRef } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { SearchAddon } from '@xterm/addon-search';
import '@xterm/xterm/css/xterm.css';
import { isTerminalFindShortcut, terminalTheme, type TerminalFrame } from '@/lib/terminals';

export interface XtermHandle {
  /** Send keys to the shell (the phone key row). */
  send: (data: string) => void;
  focus: () => void;
  selection: () => string;
  clearSelection: () => void;
  findNext: (term: string, opts?: { caseSensitive?: boolean; regex?: boolean; incremental?: boolean }) => boolean;
  findPrevious: (term: string, opts?: { caseSensitive?: boolean; regex?: boolean }) => boolean;
  clearSearch: () => void;
  /** True once the first output has been written, so a search can trust "no match". */
  ready: () => boolean;
}

interface Props {
  /** Gets a fresh socket address (a one-use ticket) for each (re)connect. */
  connect: () => Promise<string>;
  /** Live tabs of agents' commands: watch only. */
  readOnly?: boolean;
  /** Shown in the drawer: fit to the box whenever it becomes visible. */
  visible: boolean;
  /** Focus the terminal when it becomes visible (defaults to true). */
  autoFocus?: boolean;
  /** Ctrl+J (and Ctrl+`) belong to the app: they toggle the drawer. */
  onToggleKey?: () => void;
  /** Cmd+F / Ctrl+Shift+F open scrollback search in the drawer. */
  onFindKey?: () => void;
  onSelection?: (text: string) => void;
  onExit?: (code: number | null) => void;
  onClosed?: () => void;
  /** Called once, after the first output is in the buffer (searchable). */
  onReady?: () => void;
  /** With the Ctrl key of the phone key row held, the next key is sent as Ctrl+key. */
  ctrlArmed?: boolean;
  onCtrlUsed?: () => void;
}

const RETRY_MS = [500, 1000, 2000, 4000, 8000, 15000];

/** One terminal: xterm.js on screen, the shell behind a websocket. */
export const XtermView = forwardRef<XtermHandle, Props>(function XtermView(props, ref) {
  const box = useRef<HTMLDivElement>(null);
  const term = useRef<Terminal | null>(null);
  const fit = useRef<FitAddon | null>(null);
  const search = useRef<SearchAddon | null>(null);
  const suppressSelection = useRef(false);
  // The current selection is a search match (not the person's own), so
  // clearSearch may drop it.
  const searchSelected = useRef(false);
  const hasOutput = useRef(false);
  const socket = useRef<WebSocket | null>(null);
  const latest = useRef(props);
  latest.current = props;

  const send = (data: string) => {
    const ws = socket.current;
    if (!data || latest.current.readOnly || !ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ t: 'in', d: data }));
  };

  const runSearchAction = <T,>(fn: () => T): T => {
    suppressSelection.current = true;
    try {
      return fn();
    } finally {
      suppressSelection.current = false;
    }
  };

  useImperativeHandle(ref, () => ({
    send,
    focus: () => term.current?.focus(),
    selection: () => term.current?.getSelection() ?? '',
    clearSelection: () => term.current?.clearSelection(),
    findNext: (query, opts) => runSearchAction(() => {
      const found = search.current?.findNext(query, opts) ?? false;
      if (found) searchSelected.current = true;
      return found;
    }),
    findPrevious: (query, opts) => runSearchAction(() => {
      const found = search.current?.findPrevious(query, opts) ?? false;
      if (found) searchSelected.current = true;
      return found;
    }),
    clearSearch: () => runSearchAction(() => {
      search.current?.clearDecorations();
      // Leave a selection the person made by hand alone.
      if (searchSelected.current) term.current?.clearSelection();
      searchSelected.current = false;
    }),
    ready: () => hasOutput.current,
  }));

  useEffect(() => {
    if (!box.current) return undefined;
    const xterm = new Terminal({
      cursorBlink: !props.readOnly,
      disableStdin: Boolean(props.readOnly),
      // Agents' command output has bare newlines.
      convertEol: Boolean(props.readOnly),
      fontFamily: "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: 13,
      lineHeight: 1.25,
      scrollback: 5000,
      allowProposedApi: false,
      theme: terminalTheme(),
    });
    const fitter = new FitAddon();
    const searcher = new SearchAddon();
    xterm.loadAddon(fitter);
    xterm.loadAddon(searcher);
    xterm.open(box.current);
    term.current = xterm;
    fit.current = fitter;
    search.current = searcher;

    xterm.attachCustomKeyEventHandler((event) => {
      if (event.type !== 'keydown') return true;
      const mod = event.ctrlKey || event.metaKey;
      const key = event.key.toLowerCase();
      if (mod && !event.altKey && (key === 'j' || event.code === 'Backquote')) {
        event.preventDefault();
        latest.current.onToggleKey?.();
        return false;
      }
      // Find in terminal: Cmd+F or Ctrl+Shift+F (leave plain Ctrl+F for shell readline).
      if (isTerminalFindShortcut(event)) {
        event.preventDefault();
        event.stopPropagation();
        latest.current.onFindKey?.();
        return false;
      }
      // Copy: Ctrl+Shift+C, or Ctrl+C with text selected (otherwise Ctrl+C interrupts).
      if (mod && key === 'c' && (event.shiftKey || xterm.hasSelection())) {
        const text = xterm.getSelection();
        if (text) void navigator.clipboard?.writeText(text).catch(() => undefined);
        event.preventDefault();
        return false;
      }
      // Paste: leave Ctrl+V / Ctrl+Shift+V to the browser's paste, which xterm reads.
      if (mod && key === 'v') return false;
      return true;
    });
    const input = xterm.onData((data) => {
      // The phone key row's Ctrl: the next letter typed goes as Ctrl+letter.
      if (latest.current.ctrlArmed && data.length === 1) {
        const code = data.toUpperCase().charCodeAt(0);
        if (code >= 64 && code <= 95) {
          send(String.fromCharCode(code - 64));
          latest.current.onCtrlUsed?.();
          return;
        }
      }
      send(data);
    });
    const selection = xterm.onSelectionChange(() => {
      if (suppressSelection.current) return;
      searchSelected.current = false;
      latest.current.onSelection?.(xterm.getSelection());
    });
    const resize = xterm.onResize(({ cols, rows }) => {
      const ws = socket.current;
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: 'resize', c: cols, r: rows }));
    });

    // Output is parsed asynchronously: mark ready from write's callback so a
    // search run on onReady sees the text.
    const markReady = () => {
      if (!alive || hasOutput.current) return;
      hasOutput.current = true;
      latest.current.onReady?.();
    };
    let alive = true;
    let attempt = 0;
    let finished = false;
    let timer: number | undefined;
    const retry = () => {
      const wait = RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)];
      attempt += 1;
      timer = window.setTimeout(() => { void open(); }, wait);
    };
    const open = async () => {
      if (!alive) return;
      let url: string;
      try {
        url = await latest.current.connect();
      } catch (err) {
        if (!alive) return;
        const status = (err as { response?: { status?: number } })?.response?.status;
        // Gone (closed elsewhere, the server restarted, or not ours to use): say so.
        if (status === 403 || status === 404) latest.current.onClosed?.();
        // Anything else (offline for a moment, a slow server): try again.
        else retry();
        return;
      }
      if (!alive) return;
      const ws = new WebSocket(url);
      socket.current = ws;
      ws.onopen = () => {
        attempt = 0;
        try { fitter.fit(); } catch { /* hidden */ }
        ws.send(JSON.stringify({ t: 'resize', c: xterm.cols, r: xterm.rows }));
      };
      ws.onmessage = (event) => {
        let frame: TerminalFrame;
        try {
          frame = JSON.parse(String(event.data)) as TerminalFrame;
        } catch {
          return;
        }
        if (frame.t === 'hello') {
          // Everything shown so far: start from it, so a reconnect doesn't repeat lines.
          xterm.reset();
          // Watch-only tabs have nowhere to type: no cursor.
          if (latest.current.readOnly) xterm.write('\x1b[?25l');
          if (frame.d) xterm.write(frame.d, markReady);
          else markReady();
        } else if (frame.t === 'out') {
          xterm.write(frame.d, markReady);
        } else if (frame.t === 'reset') {
          // This view fell behind: everything shown so far, from the top.
          xterm.reset();
          if (latest.current.readOnly) xterm.write('\x1b[?25l');
          if (frame.d) xterm.write(frame.d, markReady);
          else markReady();
        } else if (frame.t === 'exit') {
          finished = true;
          latest.current.onExit?.(frame.code);
        } else if (frame.t === 'closed') {
          finished = true;
          latest.current.onClosed?.();
        }
      };
      ws.onclose = (event) => {
        if (socket.current === ws) socket.current = null;
        if (!alive || finished || (event.code === 4401 && attempt > 2)) return;
        retry();
      };
    };
    void open();

    // Follow the app's theme (Settings, Appearance, or the system's light/dark).
    const retheme = () => { xterm.options.theme = terminalTheme(); };
    const watcher = new MutationObserver(retheme);
    watcher.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-theme', 'style'] });
    const media = window.matchMedia?.('(prefers-color-scheme: dark)');
    media?.addEventListener?.('change', retheme);

    const sizer = new ResizeObserver(() => {
      if (!box.current || box.current.offsetParent === null) return;
      try { fitter.fit(); } catch { /* not laid out yet */ }
    });
    sizer.observe(box.current);

    return () => {
      alive = false;
      window.clearTimeout(timer);
      sizer.disconnect();
      watcher.disconnect();
      media?.removeEventListener?.('change', retheme);
      input.dispose();
      selection.dispose();
      resize.dispose();
      socket.current?.close();
      socket.current = null;
      // xterm.dispose() disposes the search addon (and its decorations) too.
      search.current = null;
      fit.current = null;
      xterm.dispose();
      term.current = null;
    };
    // The terminal lives as long as its tab; props are read through `latest`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!props.visible) return;
    const id = window.requestAnimationFrame(() => {
      try { fit.current?.fit(); } catch { /* hidden */ }
      if (!props.readOnly && (latest.current.autoFocus ?? true)) term.current?.focus();
    });
    return () => window.cancelAnimationFrame(id);
  }, [props.visible, props.readOnly]);

  return <div ref={box} className="h-full w-full overflow-hidden px-2 pt-1.5" data-testid="xterm" />;
});
