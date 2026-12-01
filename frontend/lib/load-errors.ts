// Shared "the call failed" display logic, kept apart from "empty because there
// is nothing". Pure strings/functions so the screens and their tests agree on
// one source of truth (node:test imports this file directly).

/* ---- TPO-SILENT-1: desk sign-off queue (GET /memos/pending) ---- */

export const SIGN_OFF_QUEUE_ERROR = "Couldn't load the sign-off queue. Try again.";

/** The desk headline. On a failed /memos/pending fetch the all-clear text is
 *  replaced by the error line; a successful load keeps today's wording.
 *  Lines are separated by "\n" (the page renders them on separate lines). */
export function deskHeadline(opts: {
  memosFailed: boolean;
  unfunded: number;
  queueCount: number;
  quarter: number;
}): string {
  if (opts.memosFailed) return SIGN_OFF_QUEUE_ERROR;
  const items = `${opts.queueCount} item${opts.queueCount === 1 ? "" : "s"}`;
  return opts.unfunded > 0
    ? `Q${opts.quarter} estimates are due.\n${items} need your signature.`
    : `The book is current.\n${items} on your desk.`;
}
