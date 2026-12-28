import {
  GESTURE_WINDOW_MS,
  MAX_INTENTS_PER_SECOND,
  RAF_COALESCE_INTERVAL_MS,
  type UiIntent,
  type UiIntentKind,
} from './vdomTypes';

const ALLOWED_INTENT_KINDS: ReadonlySet<string> = new Set<UiIntentKind>([
  'send_action',
  'open_stage',
  'copy',
  'download',
]);

export interface GestureEventLike {
  isTrusted?: boolean;
}

export interface IntentGateDecision {
  allowed: boolean;
  reason?: string;
}

export interface GestureGateOptions {
  gestureWindowMs?: number;
  maxIntentsPerSecond?: number;
  now?: () => number;
}

const RATE_WINDOW_MS = 1000;

/**
 * Enforces user-activation (`isTrusted`) and per-second rate limiting for
 * host UI intents (`send_action`, `open_stage`, `copy`, `download`).
 */
export class GestureGate {
  private readonly gestureWindowMs: number;
  private readonly maxIntentsPerSecond: number;
  private readonly nowFn: () => number;
  private lastTrustedAt: number | null = null;
  private intentTimestamps: number[] = [];
  private _droppedCount = 0;

  constructor(options: GestureGateOptions = {}) {
    this.gestureWindowMs =
      typeof options.gestureWindowMs === 'number' &&
      Number.isFinite(options.gestureWindowMs) &&
      options.gestureWindowMs > 0
        ? options.gestureWindowMs
        : GESTURE_WINDOW_MS;
    this.maxIntentsPerSecond =
      typeof options.maxIntentsPerSecond === 'number' &&
      Number.isFinite(options.maxIntentsPerSecond) &&
      options.maxIntentsPerSecond > 0
        ? Math.floor(options.maxIntentsPerSecond)
        : MAX_INTENTS_PER_SECOND;
    this.nowFn = options.now ?? (() => Date.now());
  }

  get droppedCount(): number {
    return this._droppedCount;
  }

  /**
   * Opens or refreshes the gesture window ONLY when `evt.isTrusted === true`.
   */
  recordTrustedEvent(evt: GestureEventLike | null | undefined, now?: number): boolean {
    if (!evt || evt.isTrusted !== true) {
      return false;
    }
    const ts = this.resolveNow(now);
    this.lastTrustedAt = ts;
    return true;
  }

  /**
   * Whether a verified trusted gesture occurred within the active window.
   */
  hasActiveGesture(now?: number): boolean {
    if (this.lastTrustedAt === null) return false;
    const ts = this.resolveNow(now);
    const elapsed = ts - this.lastTrustedAt;
    return elapsed >= 0 && elapsed <= this.gestureWindowMs;
  }

  /**
   * Authorizes a UI intent only when a verified `isTrusted` gesture occurred
   * within the gesture window AND fewer than `maxIntentsPerSecond` intents
   * were dispatched in the trailing 1000ms sliding window.
   */
  canDispatchIntent(intent: UiIntent, now?: number): IntentGateDecision {
    if (!intent || typeof intent !== 'object' || !ALLOWED_INTENT_KINDS.has(intent.kind)) {
      this._droppedCount += 1;
      return { allowed: false, reason: 'invalid_intent_kind' };
    }

    const ts = this.resolveNow(now);

    if (!this.hasActiveGesture(ts)) {
      this._droppedCount += 1;
      return { allowed: false, reason: 'missing_trusted_gesture' };
    }

    const cutoff = ts - RATE_WINDOW_MS;
    this.intentTimestamps = this.intentTimestamps.filter((t) => t > cutoff && t <= ts);

    if (this.intentTimestamps.length >= this.maxIntentsPerSecond) {
      this._droppedCount += 1;
      return { allowed: false, reason: 'rate_limit_exceeded' };
    }

    this.intentTimestamps.push(ts);
    return { allowed: true };
  }

  reset(): void {
    this.lastTrustedAt = null;
    this.intentTimestamps = [];
    this._droppedCount = 0;
  }

  private resolveNow(override?: number): number {
    if (typeof override === 'number' && Number.isFinite(override)) {
      return override;
    }
    return this.nowFn();
  }
}

export interface RafCoalescer<T> {
  push: (value: T) => void;
  flushNow: () => void;
  cancel: () => void;
  pending: () => boolean;
}

/**
 * Coalesces high-frequency bursts via `requestAnimationFrame` so `onFlush`
 * runs at most once every `minIntervalMs` (default 33ms -> <= 30 Hz),
 * always delivering the latest pushed value.
 */
export function createRafCoalescer<T>(
  onFlush: (latest: T) => void,
  minIntervalMs = RAF_COALESCE_INTERVAL_MS,
  nowFn?: () => number,
): RafCoalescer<T> {
  const interval =
    typeof minIntervalMs === 'number' && Number.isFinite(minIntervalMs) && minIntervalMs >= 0
      ? minIntervalMs
      : RAF_COALESCE_INTERVAL_MS;

  const getNow =
    nowFn ??
    (() => (typeof performance !== 'undefined' && typeof performance.now === 'function'
      ? performance.now()
      : Date.now()));

  const hasRaf =
    typeof requestAnimationFrame === 'function' && typeof cancelAnimationFrame === 'function';

  let latest: T | undefined;
  let hasPending = false;
  let rafId: number | null = null;
  let timerId: ReturnType<typeof setTimeout> | null = null;
  let lastFlushAt = Number.NEGATIVE_INFINITY;

  const clearScheduled = () => {
    if (rafId !== null && hasRaf) {
      cancelAnimationFrame(rafId);
    }
    rafId = null;
    if (timerId !== null) {
      clearTimeout(timerId);
    }
    timerId = null;
  };

  const deliver = (now: number) => {
    if (!hasPending) return;
    const value = latest as T;
    latest = undefined;
    hasPending = false;
    lastFlushAt = now;
    onFlush(value);
  };

  const schedule = () => {
    if (rafId !== null || timerId !== null) return;
    if (hasRaf) {
      rafId = requestAnimationFrame(() => {
        rafId = null;
        if (!hasPending) return;
        const now = getNow();
        if (now - lastFlushAt >= interval) {
          deliver(now);
        } else {
          schedule();
        }
      });
    } else {
      const elapsed = getNow() - lastFlushAt;
      const wait = elapsed >= interval ? 0 : Math.max(0, Math.ceil(interval - elapsed));
      timerId = setTimeout(() => {
        timerId = null;
        if (!hasPending) return;
        deliver(getNow());
      }, wait);
    }
  };

  return {
    push(value: T) {
      latest = value;
      hasPending = true;
      schedule();
    },
    flushNow() {
      clearScheduled();
      if (hasPending) {
        deliver(getNow());
      }
    },
    cancel() {
      clearScheduled();
      hasPending = false;
      latest = undefined;
    },
    pending() {
      return hasPending;
    },
  };
}
