interface ControlEchoState {
  currentSeq: number;
  hasPending: boolean;
  pendingValue: unknown;
  lastLocalValue: unknown;
}

/**
 * Protects live controlled inputs (typing, slider drags, toggles, selects)
 * from being overwritten by stale in-flight Worker VDOM patches.
 *
 * Each local user edit increments a per-control monotonic `inputSeq` and
 * records the pending local value. Worker values with `workerAckSeq < currentSeq`
 * are ignored until the Worker catches up and acknowledges `>= currentSeq`.
 */
export class InputEchoGuard {
  private readonly controls = new Map<string, ControlEchoState>();

  /**
   * Increments the monotonic `inputSeq` for `controlId`, stores the pending
   * local value, and returns the new sequence number.
   */
  nextSeq(controlId: string, localValue: unknown): number {
    const existing = this.controls.get(controlId);
    const next = (existing?.currentSeq ?? 0) + 1;
    this.controls.set(controlId, {
      currentSeq: next,
      hasPending: true,
      pendingValue: localValue,
      lastLocalValue: localValue,
    });
    return next;
  }

  /**
   * Returns `false` while `workerAckSeq < currentSeq` so stale in-flight
   * Worker patches never clobber live local edits.
   */
  shouldAcceptWorkerValue(controlId: string, workerAckSeq: number): boolean {
    const entry = this.controls.get(controlId);
    if (!entry) return true;
    const ack =
      typeof workerAckSeq === 'number' && Number.isFinite(workerAckSeq) ? workerAckSeq : 0;
    return ack >= entry.currentSeq;
  }

  /**
   * Clears the pending local override once the Worker has acknowledged at
   * least `currentSeq`. Keeps `currentSeq` monotonic for subsequent edits.
   */
  acknowledge(controlId: string, ackSeq: number): boolean {
    const entry = this.controls.get(controlId);
    if (!entry) return false;
    const ack = typeof ackSeq === 'number' && Number.isFinite(ackSeq) ? ackSeq : 0;
    if (ack < entry.currentSeq) {
      return false;
    }
    entry.hasPending = false;
    entry.pendingValue = undefined;
    return true;
  }

  getCurrentSeq(controlId: string): number {
    return this.controls.get(controlId)?.currentSeq ?? 0;
  }

  hasPending(controlId: string): boolean {
    return this.controls.get(controlId)?.hasPending ?? false;
  }

  getPendingValue<T = unknown>(controlId: string): { hasPending: boolean; value: T | undefined } {
    const entry = this.controls.get(controlId);
    if (!entry || !entry.hasPending) {
      return { hasPending: false, value: undefined };
    }
    return { hasPending: true, value: entry.pendingValue as T };
  }

  getLocalValue<T = unknown>(controlId: string): T | undefined {
    const entry = this.controls.get(controlId);
    if (!entry) return undefined;
    return (entry.hasPending ? entry.pendingValue : entry.lastLocalValue) as T;
  }

  /**
   * Pure value resolution for render: picks the Worker value only when no
   * unacknowledged local edit is pending and `workerAckSeq` is not stale.
   */
  resolveValue<T>(controlId: string, workerValue: T, workerAckSeq?: number): T {
    const entry = this.controls.get(controlId);
    if (!entry) return workerValue;

    if (typeof workerAckSeq === 'number' && Number.isFinite(workerAckSeq)) {
      if (workerAckSeq >= entry.currentSeq) {
        return workerValue;
      }
      return (entry.hasPending ? entry.pendingValue : entry.lastLocalValue) as T;
    }

    if (entry.hasPending) {
      return entry.pendingValue as T;
    }
    return workerValue;
  }

  clear(controlId?: string): void {
    if (controlId === undefined) {
      this.controls.clear();
    } else {
      this.controls.delete(controlId);
    }
  }
}
