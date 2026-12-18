import { act, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import OpenFromNotifications from './OpenFromNotifications';

class FakeServiceWorker {
  constructor(public scriptURL: string) {}
}

let worker: EventTarget;

function Where() {
  const location = useLocation();
  return <span data-testid="where">{`${location.pathname}${location.search}`}</span>;
}

function setup() {
  render(
    <MemoryRouter initialEntries={['/home']}>
      <OpenFromNotifications />
      <Where />
    </MemoryRouter>,
  );
}

function ask(url: unknown, { origin = window.location.origin, script = `${window.location.origin}/sw.js` } = {}) {
  const port = { postMessage: vi.fn() };
  const event = new Event('message');
  Object.defineProperties(event, {
    data: { value: { type: 'cognitrix:open', url } },
    origin: { value: origin },
    source: { value: new FakeServiceWorker(script) },
    ports: { value: [port] },
  });
  act(() => { worker.dispatchEvent(event); });
  return port;
}

beforeEach(() => {
  worker = new EventTarget();
  Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: worker });
  vi.stubGlobal('ServiceWorker', FakeServiceWorker);
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete (navigator as unknown as { serviceWorker?: unknown }).serviceWorker;
});

describe('opening a page from a notification', () => {
  it('opens a page of this site when our worker asks, and says so', () => {
    setup();
    const port = ask('/tasks/t1?run=2');
    expect(screen.getByTestId('where').textContent).toBe('/tasks/t1?run=2');
    expect(port.postMessage).toHaveBeenCalledWith({ type: 'cognitrix:opened' });
  });

  it.each(['https://evil.example/x', '//evil.example', '/\\evil.example', '/a\u0000b', 42])('ignores %s and leaves it to the worker', (url) => {
    setup();
    const port = ask(url);
    expect(screen.getByTestId('where').textContent).toBe('/home');
    expect(port.postMessage).not.toHaveBeenCalled();
  });

  it('only listens to our own worker', () => {
    setup();
    expect(ask('/inbox', { script: `${window.location.origin}/other.js` }).postMessage).not.toHaveBeenCalled();
    expect(ask('/inbox', { origin: 'https://evil.example' }).postMessage).not.toHaveBeenCalled();
    expect(screen.getByTestId('where').textContent).toBe('/home');
  });

  it('opens page notifications asked for with a window event', () => {
    setup();
    act(() => { window.dispatchEvent(new CustomEvent('cognitrix:open', { detail: '//evil.example' })); });
    expect(screen.getByTestId('where').textContent).toBe('/home');
    act(() => { window.dispatchEvent(new CustomEvent('cognitrix:open', { detail: '/board' })); });
    expect(screen.getByTestId('where').textContent).toBe('/board');
  });
});
