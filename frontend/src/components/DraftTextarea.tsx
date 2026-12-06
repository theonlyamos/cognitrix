import { forwardRef, useImperativeHandle, useLayoutEffect, useRef, type TextareaHTMLAttributes } from 'react';
import { useDraftText, type DraftStore } from '@/lib/composerDraft';

type Props = Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, 'value' | 'defaultValue'> & {
  draft: DraftStore;
  /** Grow with the text up to this height (px), then scroll. */
  maxAutoHeight?: number;
};

/**
 * The chat message box. It reads its text from the draft store, so a key
 * press re-draws this box only, not the chat page around it. onChange still
 * runs; the store is updated before it.
 */
export const DraftTextarea = forwardRef<HTMLTextAreaElement, Props>(function DraftTextarea(
  { draft, maxAutoHeight = 160, onChange, ...rest },
  ref,
) {
  const value = useDraftText(draft);
  const innerRef = useRef<HTMLTextAreaElement>(null);
  useImperativeHandle(ref, () => innerRef.current as HTMLTextAreaElement);

  // Grow to fit multi-line text (then scroll).
  useLayoutEffect(() => {
    const el = innerRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, maxAutoHeight)}px`;
  }, [value, maxAutoHeight]);

  return (
    <textarea
      {...rest}
      ref={innerRef}
      value={value}
      onChange={(e) => {
        draft.set(e.target.value);
        onChange?.(e);
      }}
    />
  );
});
