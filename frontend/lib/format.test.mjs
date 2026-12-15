// TPO-MSD2-T2: the M-1 book-to-tax input parses with the app money parser.
// The old page code did `parseFloat(dollars) || 0`, which turned any bad text
// into 0 and "1,200.00" into 1.00 (parseFloat stops at the comma). The page
// now calls parseM1AdjustmentCents, which accepts commas and a leading $ and
// returns null (inline error, no submit) for anything else.
import assert from "node:assert/strict";
import test from "node:test";
import { dollarsToCents, parseM1AdjustmentCents, M1_MAX_ADJUSTMENT_CENTS } from "./format.ts";

test("dollarsToCents reads grouped text that parseFloat would truncate", () => {
  assert.equal(dollarsToCents("1,200.00"), 120000); // parseFloat gave 1.00
  assert.equal(dollarsToCents("$50,000"), 5000000);
  assert.equal(dollarsToCents("-250.5"), -25050);
  assert.equal(dollarsToCents("0"), 0);
});

test("parseM1AdjustmentCents accepts commas and a leading dollar sign", () => {
  assert.equal(parseM1AdjustmentCents("1,200.00"), 120000);
  assert.equal(parseM1AdjustmentCents("$1,200.00"), 120000);
  assert.equal(parseM1AdjustmentCents("-$1,200"), -120000);
});

test("parseM1AdjustmentCents rejects bad text with null, never 0", () => {
  for (const bad of ["", "   ", "abc", "12.3.4", "1,2O0", "Infinity", "-Infinity", "1e999"]) {
    assert.equal(parseM1AdjustmentCents(bad), null, `expected null for ${JSON.stringify(bad)}`);
  }
});

test("parseM1AdjustmentCents gates the raw text before any Number conversion", () => {
  // TPO-MSD2-R1-2: forms Number would happily (mis)read, bad grouping and
  // over-precise cents must be rejected by the shape check itself.
  const bad = ["1,20", "12 34", "0x10", "0b101", "1e3", "5$", "1,2,3", "1.005"];
  for (const text of bad) {
    assert.equal(parseM1AdjustmentCents(text), null, `expected null for ${JSON.stringify(text)}`);
  }
});

test("parseM1AdjustmentCents enforces the sane magnitude bound", () => {
  assert.equal(parseM1AdjustmentCents("1000000000"), M1_MAX_ADJUSTMENT_CENTS); // exactly $1B
  assert.equal(parseM1AdjustmentCents("-1000000000"), -M1_MAX_ADJUSTMENT_CENTS);
  assert.equal(parseM1AdjustmentCents("1,000,000,000.01"), null);
  assert.equal(parseM1AdjustmentCents("99999999999999999999"), null); // beyond safe integers
});
