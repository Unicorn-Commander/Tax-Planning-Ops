// TPO-SWALLOW-BOOKSCAN-1: one source of truth for the row label that says a
// scan-book row could NOT be scored (opportunity_scored=false, the backend
// sends an opportunity_error reason). Unscored rows sort last in the API;
// every ranked surface must also SAY so on the row instead of letting an
// unscorable file look like an earned rank. Pure strings/functions so the
// screens and their tests agree (node:test imports this file directly and
// renders ScanUnscoredMark through react-dom/server).

import { createElement, type ReactElement } from "react";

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

export interface ScanUnscoredMarkProps {
  /** The scan row; the label is computed from its score fields. */
  row?: ScanScoreFields | null;
  /** Precomputed label (e.g. a per-client map); wins over `row` when set. */
  label?: string | null;
  className?: string;
}

/** The visible "Not scored: <reason>" mark for one scan-book row; renders
 *  nothing for scored or unknown rows. One component, four pages: the
 *  node:test render tests assert what staff actually see. */
export function ScanUnscoredMark({
  row,
  label,
  className = "mt-0.5 text-[11px] text-negative",
}: ScanUnscoredMarkProps): ReactElement | null {
  const text = label ?? notScoredLabel(row);
  if (!text) return null;
  return createElement("span", { className }, text);
}

/** Order scan rows the way the backend returns them — scored rows first, in
 *  the scan order, unscored rows last. Stable: pages that re-sort for display
 *  must never lift an unscored row above a scored one (dashboard once sorted
 *  by total tax, which put an unscorable high-tax file on top). */
export function rankScanRows<T extends ScanScoreFields>(rows: readonly T[]): T[] {
  return [...rows].sort(
    (a, b) =>
      (a.opportunity_scored === false ? 1 : 0) - (b.opportunity_scored === false ? 1 : 0)
  );
}
