import { act, fireEvent, render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { useStickToBottom } from './useStickToBottom';

type Stick = ReturnType<typeof useStickToBottom>;

function setup(opts: { enabled?: boolean } = {}) {
  const box: { stick?: Stick } = {};
  function Log({ enabled }: { enabled?: boolean }) {
    box.stick = useStickToBottom({ enabled });
    return <div data-testid="log" ref={box.stick.ref}><p>hi</p></div>;
  }
  const view = render(<Log enabled={opts.enabled} />);
  const el = view.getByTestId('log');
  let height = 1000;
  Object.defineProperty(el, 'scrollHeight', { configurable: true, get: () => height });
  Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => 400 });
  const grow = (by: number) => { height += by; act(() => box.stick!.stickNow()); };
  const scrollTo = (top: number) => { el.scrollTop = top; fireEvent.scroll(el); };
  return { el, grow, scrollTo, stick: () => box.stick!, rerender: (enabled?: boolean) => view.rerender(<Log enabled={enabled} />) };
}

describe('useStickToBottom', () => {
  it('follows new content while at the bottom', () => {
    const { el, grow, stick } = setup();
    grow(200);
    expect(el.scrollTop).toBe(1200);
    expect(stick().atBottom).toBe(true);
  });

  it('lets go when the person scrolls up, even while content keeps coming', () => {
    const { el, grow, scrollTo, stick } = setup();
    grow(0);
    act(() => scrollTo(300));
    expect(stick().atBottom).toBe(false);
    grow(500);
    expect(el.scrollTop).toBe(300);
  });

  it('lets go on a small wheel nudge up before the scroll event lands', () => {
    const { el, grow, scrollTo, stick } = setup();
    grow(0);
    act(() => { fireEvent.wheel(el, { deltaY: -5 }); });
    act(() => scrollTo(595)); // within the "near the end" band, but moving up
    grow(300);
    expect(el.scrollTop).toBe(595);
    expect(stick().atBottom).toBe(false);
  });

  it('picks up again once the person scrolls back to the end', () => {
    const { el, grow, scrollTo, stick } = setup();
    grow(0);
    act(() => scrollTo(100));
    act(() => scrollTo(590));
    expect(stick().atBottom).toBe(true);
    grow(100);
    expect(el.scrollTop).toBe(1100);
  });

  it('follow() jumps to the end and pins again', () => {
    const { el, grow, scrollTo, stick } = setup();
    grow(0);
    act(() => scrollTo(100));
    act(() => stick().follow());
    expect(el.scrollTop).toBe(1000);
    expect(stick().atBottom).toBe(true);
    grow(50);
    expect(el.scrollTop).toBe(1050);
  });

  it('does not pull while switched off, and catches up when switched on', () => {
    const { el, grow, rerender } = setup({ enabled: false });
    el.scrollTop = 0;
    grow(300);
    expect(el.scrollTop).toBe(0);
    rerender(true);
    expect(el.scrollTop).toBe(1300);
  });
});
