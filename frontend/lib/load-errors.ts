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

/* ---- TPO-SILENT-2: plan deadline catalog (GET /statutory-deadlines) ---- */

export const DEADLINE_UNAVAILABLE = "deadline unavailable";
export const DEADLINE_LOAD_ERROR = "Couldn't load statutory deadlines. Try again.";

/** Text for a contract's deadline cell when no date is known: on a failed
 *  catalog fetch say the deadline is unavailable; on a successful load return
 *  null so the page keeps today's dash (empty because there is none). */
export function deadlineCellText(failed: boolean): string | null {
  return failed ? DEADLINE_UNAVAILABLE : null;
}

/* ---- TPO-SILENT-4: memo draft save (PUT /clients/tax-years/{id}/memo) ---- */

export type MemoSaveState = "idle" | "saving" | "saved" | "failed";

export const MEMO_SAVE_FAILED_LABEL = "Save failed. Nothing was stored.";
export const MEMO_SAVE_RETRY_LABEL = "Retry";

/** The save state after a failed PUT. It must be "failed" (visible, retryable),
 *  never "idle" (which reads as "nothing happened"). */
export function memoSaveStateAfterPutFailure(): MemoSaveState {
  return "failed";
}

/* ---- TPO-SILENT-5: present deck memo load (GET /clients/tax-years/{id}/memo) ---- */

export const PRESENT_MEMO_LOAD_ERROR = "Couldn't load the memo. Try again.";

/** The deck's empty-state headline. On a failed memo fetch the sign prompt is
 *  replaced by the error line; a successful load keeps today's prompt. */
export function presentHeadline(memoFailed: boolean): string {
  return memoFailed ? PRESENT_MEMO_LOAD_ERROR : "Sign the memo to present it.";
}
