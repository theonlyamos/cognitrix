/**
 * Counts the requests that change something on the server.
 *
 * Answers that parts of a page share for a moment (lib/sharedGet.ts) are only
 * shared while this number stands still, so nothing read before a change is
 * handed out after it. It goes up when a change is sent and again when it is
 * answered, which also covers reads that began while the change was in flight.
 */
let changes = 0;

export function noteServerChange(): void {
  changes += 1;
}

export function serverChanges(): number {
  return changes;
}

let forgotten = 0;

/** Drop every shared and kept answer (signing out, and between tests). */
export function forgetSharedAnswers(): void {
  forgotten += 1;
  changes += 1;
}

/** Goes up each time everything is forgotten; answers from an earlier count are never used. */
export function forgetCount(): number {
  return forgotten;
}
