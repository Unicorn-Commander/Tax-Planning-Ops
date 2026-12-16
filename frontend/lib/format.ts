// Money lives as integer cents on the wire; humans type and read dollars.

export function centsToUSD(cents: number | null | undefined): string {
  return ((cents ?? 0) / 100).toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 0,
  });
}

/** Parse a free-form dollar string ("$50,000", "50000.50") to integer cents. */
export function dollarsToCents(input: string): number | null {
  const cleaned = input.replace(/[$,\s]/g, "");
  if (cleaned === "") return null;
  const value = Number(cleaned);
  if (!Number.isFinite(value)) return null;
  return Math.round(value * 100);
}

export function centsToDollarString(cents: number | null | undefined): string {
  if (cents === null || cents === undefined) return "";
  return String(cents / 100);
}

// Sane bound for the M-1 book-to-tax adjustment: +/- $1,000,000,000. Mirrors
// the backend range check (BookToTaxAdjustmentIn, TPO-MSD2-T2).
export const M1_MAX_ADJUSTMENT_CENTS = 100_000_000_000;

// TPO-MSD2-R1-2: strict text gate BEFORE any conversion. Shape: optional sign,
// optional leading $, then digits or correctly grouped digits (d{1,3}(,ddd)+),
// then at most two decimal places. Number() is way too generous (0x10 = 16,
// 0b101 = 5, 1e3 = 1000, "12 34" = NaN-but-later, "1,20" cleaned to 120), so
// raw text that is not this shape returns null and never reaches a converter.
const M1_STRICT_MONEY_TEXT = /^[+-]?\$?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?$/;

/** Parse the M-1 adjustment input to integer cents. The raw text must match
 *  the strict money shape above (commas only in d{1,3}(,ddd) grouping, an
 *  optional sign and/or leading $, at most two decimals); anything else, and
 *  anything beyond the bound, returns null so the caller shows an inline
 *  error and does NOT submit (never a silent 0: the old
 *  `parseFloat(x) || 0` read "1,200.00" as $1). */
export function parseM1AdjustmentCents(input: string): number | null {
  if (!M1_STRICT_MONEY_TEXT.test(input)) return null;
  const value = Number(input.replace(/[$,]/g, ""));
  const cents = Math.round(value * 100);
  if (!Number.isSafeInteger(cents)) return null;
  if (Math.abs(cents) > M1_MAX_ADJUSTMENT_CENTS) return null;
  return cents;
}

export function percent(rate: number | string | null | undefined): string {
  const n = typeof rate === "string" ? Number(rate) : (rate ?? 0);
  return `${(n * 100).toFixed(1)}%`;
}
