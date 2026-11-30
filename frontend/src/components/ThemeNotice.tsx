import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTheme, type ThemeUndo } from '@/context/ThemeContext';
import { errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';

export interface ThemeChange {
  name: string;
  previous: ThemeUndo;
}

const CHANGE = /^Theme changed: ([\s\S]+?) \([^)]*\)\. Previous: (\{.*\})$/;

function parseChange(line: string): ThemeChange | null {
  const m = CHANGE.exec(line.trim());
  if (!m) return null;
  try {
    return { name: m[1], previous: JSON.parse(m[2]) as ThemeChange['previous'] };
  } catch {
    return null;
  }
}

const toolKey = (name: string) => name.replace(/_/g, ' ').trim().toLowerCase();

/** A Set Theme tool result: "Theme changed: Nord (light: …). Previous: {...}", maybe with a note for the agent on later lines. */
export function themeChange(toolName: string, result?: string | null): ThemeChange | null {
  if (!result || toolKey(toolName) !== 'set theme') return null;
  return parseChange(result.trim().split('\n')[0]);
}

/**
 * Every theme change a tool call made: a Set Theme call, or a Run Code script
 * that called Set Theme (its output copies each change onto a line of its own).
 */
export function themeChanges(toolName: string, result?: string | null): ThemeChange[] {
  if (!result) return [];
  const key = toolKey(toolName);
  if (key === 'set theme') {
    const one = themeChange(toolName, result);
    return one ? [one] : [];
  }
  if (key !== 'run code') return [];
  const seen = new Set<string>();
  const out: ThemeChange[] = [];
  for (const line of result.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed.startsWith('Theme changed: ') || seen.has(trimmed)) continue;
    const change = parseChange(trimmed);
    if (change) {
      seen.add(trimmed);
      out.push(change);
    }
  }
  return out;
}

/** "Theme changed to Nord · Undo · Customize", under a call that changed the theme; it also shows the change at once. */
export function ThemeNotice({ toolName, result }: { toolName: string; result?: string | null }) {
  const changes = themeChanges(toolName, result);
  if (!changes.length) return null;
  return (
    <>
      {changes.map((change, i) => <ThemeChangeNote key={i} change={change} />)}
    </>
  );
}

function ThemeChangeNote({ change }: { change: ThemeChange }) {
  const { refresh, restore } = useTheme();
  const [state, setState] = useState<'idle' | 'busy' | 'undone'>('idle');
  const [error, setError] = useState<string | null>(null);
  const fetched = useRef(false);

  // The agent changed the account's theme: take it now rather than on the next focus.
  useEffect(() => {
    if (fetched.current) return;
    fetched.current = true;
    void refresh();
  }, [refresh]);

  const undo = async () => {
    setState('busy');
    setError(null);
    try {
      await restore(change.previous);
      setState('undone');
    } catch (e) {
      setState('idle');
      setError(errorMessage(e, tr('ui.themeNotice.couldNotUndo')));
    }
  };

  return (
    <div role="note" className="inline-flex max-w-2xl flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-line bg-panel px-3 py-2 text-[12.5px]">
      <span className="text-accent-ink" aria-hidden>◐</span>
      <span className="text-fg-dim">{state === 'undone' ? tr('ui.themeNotice.themeChangeUndone') : tr('ui.themeNotice.themeChanged')}</span>
      <span className={state === 'undone' ? 'text-fg-dim line-through' : 'font-medium'}>{change.name}</span>
      {state !== 'undone' && (
        <button type="button" onClick={() => void undo()} disabled={state === 'busy'}
          className="text-accent-ink hover:underline disabled:opacity-60">{tr('ui.themeNotice.undo')}</button>
      )}
      <span className="text-fg-dim" aria-hidden>·</span>
      <Link to="/settings/appearance" className="text-accent-ink hover:underline">{tr('ui.themeNotice.customize')}</Link>
      {error && <span role="alert" className="text-danger-ink">{error}</span>}
    </div>
  );
}
