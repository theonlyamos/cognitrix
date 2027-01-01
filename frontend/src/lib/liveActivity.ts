import { normalizeStepStatus, type RunPreviewState, type RunStep } from '@/lib/toolSummary';

const RASTER_DATA_IMAGE_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i;
const GENERIC_WINDOW_LABEL_RE = /^Window\s+\S+$/i;

function isGenericWindowLabel(label?: string): boolean {
  return !label || !label.trim() || GENERIC_WINDOW_LABEL_RE.test(label.trim());
}

/**
 * Parse a `run_steps` SSE payload into normalized steps.
 * Returns `null` when no valid non-blank steps exist.
 */
export function parseRunSteps(raw: unknown): RunStep[] | null {
  let list: unknown = raw;
  if (typeof list === 'string') {
    try {
      list = JSON.parse(list);
    } catch {
      return null;
    }
  }
  if (!Array.isArray(list)) return null;
  const steps: RunStep[] = [];
  for (const item of list) {
    if (typeof item === 'string') {
      const title = item.replace(/\s+/g, ' ').trim();
      if (title) steps.push({ title, status: 'pending' });
      continue;
    }
    if (!item || typeof item !== 'object') continue;
    const rec = item as Record<string, unknown>;
    const rawTitle = [rec.title, rec.content, rec.label, rec.name, rec.step, rec.text, rec.description, rec.task, rec.activeForm]
      .find((v): v is string => typeof v === 'string' && v.trim().length > 0);
    if (!rawTitle) continue;
    steps.push({
      title: rawTitle.replace(/\s+/g, ' ').trim(),
      status: normalizeStepStatus(rec),
    });
  }
  return steps.length > 0 ? steps : null;
}

/**
 * Merge a `run_preview` SSE event into the current live preview state.
 * - Accepts only raster base64 image data URLs (`png|jpeg|jpg|webp|gif`).
 * - Clears `image`/`width`/`height` when a point-only event targets a different `window_id`.
 * - Preserves `image`/`width`/`height`/`windowId` and descriptive window labels across
 *   same-window or omitted-`window_id` updates.
 */
export function mergeRunPreview(
  prev: RunPreviewState | null,
  event: Record<string, unknown>,
): RunPreviewState {
  const rawWindowId = event.window_id ?? event.windowId;
  const windowId =
    typeof rawWindowId === 'number' && Number.isFinite(rawWindowId)
      ? rawWindowId
      : typeof rawWindowId === 'string' && rawWindowId.trim()
        ? rawWindowId.trim()
        : undefined;

  const windowLabel = typeof event.window_label === 'string' && event.window_label.trim()
    ? event.window_label.trim()
    : typeof event.window === 'string' && event.window.trim()
      ? event.window.trim()
      : undefined;

  const toolName = typeof event.tool_name === 'string' && event.tool_name.trim()
    ? event.tool_name.trim()
    : typeof event.tool === 'string' && event.tool.trim()
      ? event.tool.trim()
      : undefined;

  const image = typeof event.image === 'string' && RASTER_DATA_IMAGE_RE.test(event.image)
    ? event.image
    : undefined;
  const width = typeof event.width === 'number' && Number.isFinite(event.width) ? event.width : undefined;
  const height = typeof event.height === 'number' && Number.isFinite(event.height) ? event.height : undefined;
  const point = event.point && typeof event.point === 'object' && !Array.isArray(event.point)
    ? (event.point as RunPreviewState['point'])
    : undefined;

  const sameWindow =
    windowId === undefined
    || (prev?.windowId !== undefined && String(windowId) === String(prev.windowId));

  const effectiveWindowId = windowId !== undefined ? windowId : (sameWindow ? prev?.windowId : undefined);
  const effectiveWindow =
    sameWindow && prev?.window && !isGenericWindowLabel(prev.window) && isGenericWindowLabel(windowLabel)
      ? prev.window
      : (windowLabel ?? (sameWindow ? prev?.window : undefined));

  if (image) {
    return {
      image,
      width,
      height,
      window: effectiveWindow,
      ...(effectiveWindowId !== undefined ? { windowId: effectiveWindowId } : {}),
      tool: toolName,
      point,
      updatedAt: Date.now(),
    };
  }

  if (!sameWindow) {
    return {
      ...(effectiveWindow !== undefined ? { window: effectiveWindow } : {}),
      ...(effectiveWindowId !== undefined ? { windowId: effectiveWindowId } : {}),
      ...(toolName !== undefined ? { tool: toolName } : {}),
      ...(point !== undefined ? { point } : {}),
      updatedAt: Date.now(),
    };
  }

  return {
    ...prev,
    ...(effectiveWindow !== undefined ? { window: effectiveWindow } : {}),
    ...(effectiveWindowId !== undefined ? { windowId: effectiveWindowId } : {}),
    ...(toolName !== undefined ? { tool: toolName } : {}),
    ...(point !== undefined ? { point } : {}),
    updatedAt: Date.now(),
  };
}
