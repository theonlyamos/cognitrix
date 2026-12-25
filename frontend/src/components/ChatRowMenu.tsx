import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { createPortal } from 'react-dom';

export interface ChatRowAction {
  label: string;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
}

const MENU_WIDTH = 160;
const VIEWPORT_MARGIN = 8;
const MENU_GAP = 4;
const MENU_MAX_CAP = 420;

/** The "more" button on a chat list row: rename, pin, archive, export, delete. */
export function ChatRowMenu({ label, actions, compact = false }: { label: string; actions: ChatRowAction[]; /** A borderless button for the sidebar's rows. */ compact?: boolean }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [place, setPlace] = useState<CSSProperties>({});

  // Portal the menu to document.body with fixed, viewport-clamped positioning
  // so overflow-y-auto lists and sibling rows' hover actions never clip or cover it.
  useLayoutEffect(() => {
    if (!open) return;
    const position = () => {
      const rect = buttonRef.current?.getBoundingClientRect();
      if (!rect) return;
      const viewportW = window.innerWidth;
      const viewportH = window.innerHeight;
      const menuW = menuRef.current?.offsetWidth || MENU_WIDTH;
      const left = Math.max(VIEWPORT_MARGIN, Math.min(rect.right - menuW, viewportW - menuW - VIEWPORT_MARGIN));
      const maxH = Math.min(Math.floor(viewportH * 0.7), MENU_MAX_CAP);
      const estimatedH = menuRef.current?.scrollHeight || Math.min(actions.length * 44 + 8, maxH);
      const spaceBelow = viewportH - rect.bottom - VIEWPORT_MARGIN - MENU_GAP;
      const spaceAbove = rect.top - VIEWPORT_MARGIN - MENU_GAP;

      if (spaceBelow >= Math.min(estimatedH, maxH) || spaceBelow >= spaceAbove) {
        setPlace({
          left,
          top: Math.max(VIEWPORT_MARGIN, rect.bottom + MENU_GAP),
          maxHeight: Math.max(120, Math.min(maxH, spaceBelow)),
        });
      } else {
        setPlace({
          left,
          bottom: Math.max(VIEWPORT_MARGIN, viewportH - rect.top + MENU_GAP),
          maxHeight: Math.max(120, Math.min(maxH, spaceAbove)),
        });
      }
    };
    position();
    const onScroll = (event: Event) => {
      if (menuRef.current?.contains(event.target as Node)) return;
      position();
    };
    window.addEventListener('resize', position);
    window.addEventListener('scroll', onScroll, true);
    return () => {
      window.removeEventListener('resize', position);
      window.removeEventListener('scroll', onScroll, true);
    };
  }, [open, actions.length]);

  useEffect(() => {
    if (!open) return;
    const close = (event: MouseEvent) => {
      const target = event.target as Node;
      if (root.current?.contains(target) || menuRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false);
        buttonRef.current?.focus();
      }
    };
    document.addEventListener('mousedown', close);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', close);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  return (
    <div ref={root} className={compact ? 'relative mr-1 flex-none' : 'relative mr-2 flex-none'}>
      <button
        ref={buttonRef}
        type="button"
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className={compact
          ? 'grid h-11 w-11 place-items-center rounded-md text-fg-dim hover:bg-panel hover:text-fg md:h-[23px] md:w-[23px]'
          : 'grid h-11 w-11 place-items-center rounded border border-line text-fg-dim hover:border-fg-dim hover:text-fg md:h-8 md:w-8'}
      >
        <span aria-hidden>⋯</span>
      </button>
      {open && createPortal(
        <div
          ref={menuRef}
          role="menu"
          aria-label={label}
          style={place}
          className="fixed z-[60] max-h-[min(70dvh,420px)] w-40 overflow-y-auto overscroll-contain rounded border border-line bg-panel py-1 shadow-lg"
        >
          {actions.map((action) => (
            <button
              key={action.label}
              type="button"
              role="menuitem"
              disabled={action.disabled}
              onClick={() => {
                setOpen(false);
                action.onSelect();
              }}
              className={`block min-h-11 w-full px-3 text-left text-[13px] transition-colors hover:bg-panel-2 disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8 ${action.danger ? 'text-danger-ink' : 'text-fg'}`}
            >
              {action.label}
            </button>
          ))}
        </div>,
        document.body,
      )}
    </div>
  );
}
