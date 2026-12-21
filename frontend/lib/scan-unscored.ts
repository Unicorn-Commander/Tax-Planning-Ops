// TPO-SWALLOW-BOOKSCAN-1: one source of truth for the row label that says a
// scan-book row could NOT be scored (opportunity_scored=false, the backend
// sends an opportunity_error reason). Unscored rows sort last in the API;
// every ranked surface must also SAY so on the row instead of letting an
// unscorable file look like an earned rank. Pure strings/functions so the
// screens and their tests agree (node:test imports this file directly).

export const NOT_SCORED_PREFIX = "Not scored:";
export const NOT_SCORED_DEFAULT_REASON = "opportunity engine error";

/** The scan-book fields this label needs (a structural subset of each
 *  page's ScanRow interface). */
export interface ScanScoreFields {
  opportunity_scored?: boolean | null;
  opportunity_error?: string | null;
}

/** "Not scored: <reason>" for a row the backend marked unscored
 *  (opportunity_scored === false); null for scored or unknown rows, so the
 *  page keeps rendering the row as today. */
export function notScoredLabel(row: ScanScoreFields | null | undefined): string | null {
  if (!row || row.opportunity_scored !== false) return null;
  const reason = row.opportunity_error?.trim() || NOT_SCORED_DEFAULT_REASON;
  return `${NOT_SCORED_PREFIX} ${reason}`;
}
