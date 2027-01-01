import { describe, expect, it } from 'vitest';
import { mergeRunPreview, parseRunSteps } from '@/lib/liveActivity';
import type { RunPreviewState } from '@/lib/toolSummary';

describe('parseRunSteps', () => {
  it('returns null (not []) for empty, invalid, or blank step payloads', () => {
    expect(parseRunSteps(null)).toBeNull();
    expect(parseRunSteps(undefined)).toBeNull();
    expect(parseRunSteps([])).toBeNull();
    expect(parseRunSteps([{ title: '   ', status: 'done' }, {}])).toBeNull();
    expect(parseRunSteps('not json')).toBeNull();
    expect(parseRunSteps('[]')).toBeNull();
  });

  it('normalizes valid steps, JSON-stringified arrays, title aliases, and status aliases', () => {
    expect(
      parseRunSteps([
        { task: 'Fetch repo', status: 'succeeded' },
        { activeForm: 'Running build', status: 'started' },
        { title: 'Skip lint', status: 'skip' },
        { title: 'Deploy', status: 'errored' },
      ]),
    ).toEqual([
      { title: 'Fetch repo', status: 'done' },
      { title: 'Running build', status: 'in_progress' },
      { title: 'Skip lint', status: 'skipped' },
      { title: 'Deploy', status: 'failed' },
    ]);

    expect(parseRunSteps(JSON.stringify([{ title: 'Queued item', status: 'success' }]))).toEqual([
      { title: 'Queued item', status: 'done' },
    ]);
  });
});

describe('mergeRunPreview', () => {
  it('accepts only raster base64 data URLs and rejects SVG or non-data URLs', () => {
    const png = mergeRunPreview(null, {
      image: 'data:image/png;base64,AAAA',
      window_id: 3,
      window_label: 'Chrome',
      width: 1280,
      height: 720,
    });
    expect(png.image).toBe('data:image/png;base64,AAAA');
    expect(png.windowId).toBe(3);
    expect(png.window).toBe('Chrome');

    const webp = mergeRunPreview(null, { image: 'data:image/webp;base64,BBBB' });
    expect(webp.image).toBe('data:image/webp;base64,BBBB');

    const svg = mergeRunPreview(null, { image: 'data:image/svg+xml;base64,PHN2Zz4=' });
    expect(svg.image).toBeUndefined();

    const httpUrl = mergeRunPreview(null, { image: 'https://evil.example/img.png' });
    expect(httpUrl.image).toBeUndefined();

    const jsUrl = mergeRunPreview(null, { image: 'javascript:alert(1)' });
    expect(jsUrl.image).toBeUndefined();
  });

  it('clears image/width/height when a point-only event carries a differing window_id', () => {
    const prev: RunPreviewState = {
      image: 'data:image/jpeg;base64,CCCC',
      width: 1280,
      height: 800,
      window: 'Chrome',
      windowId: 3,
      tool: 'look_at_window',
    };

    const switched = mergeRunPreview(prev, {
      window_id: 7,
      window_label: 'Window 7',
      tool_name: 'click_in_window',
      point: { x: 250, y: 120, normalized: true },
    });

    expect(switched.image).toBeUndefined();
    expect(switched.width).toBeUndefined();
    expect(switched.height).toBeUndefined();
    expect(switched.windowId).toBe(7);
    expect(switched.window).toBe('Window 7');
    expect(switched.point).toEqual({ x: 250, y: 120, normalized: true });
  });

  it('preserves image, dimensions, windowId, and descriptive window label on same or omitted window_id', () => {
    const prev: RunPreviewState = {
      image: 'data:image/png;base64,DDDD',
      width: 1440,
      height: 900,
      window: 'Chrome',
      windowId: 3,
      tool: 'look_at_window',
    };

    // Same window_id with generic fallback "Window 3" -> keeps "Chrome" and image
    const sameWithGeneric = mergeRunPreview(prev, {
      window_id: 3,
      window_label: 'Window 3',
      tool_name: 'click_in_window',
      point: { x: 500, y: 300, normalized: true },
    });
    expect(sameWithGeneric).toMatchObject({
      image: 'data:image/png;base64,DDDD',
      width: 1440,
      height: 900,
      window: 'Chrome',
      windowId: 3,
      tool: 'click_in_window',
      point: { x: 500, y: 300, normalized: true },
    });

    // Omitted window_id and empty label -> preserves everything from prev
    const omitted = mergeRunPreview(prev, {
      window_label: '',
      point: { x: 600, y: 400, normalized: true },
    });
    expect(omitted).toMatchObject({
      image: 'data:image/png;base64,DDDD',
      width: 1440,
      height: 900,
      window: 'Chrome',
      windowId: 3,
      point: { x: 600, y: 400, normalized: true },
    });

    // Same window_id with a new descriptive title replaces the old title
    const renamed = mergeRunPreview(prev, {
      window_id: 3,
      window_label: 'Chrome — Checkout',
      image: 'data:image/gif;base64,EEEE',
      width: 1440,
      height: 900,
    });
    expect(renamed).toMatchObject({
      image: 'data:image/gif;base64,EEEE',
      window: 'Chrome — Checkout',
      windowId: 3,
    });
  });
});
