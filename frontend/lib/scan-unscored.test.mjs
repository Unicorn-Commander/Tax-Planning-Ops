import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { NOT_SCORED_PREFIX, notScoredLabel } from "./scan-unscored.ts";

const here = dirname(fileURLToPath(import.meta.url));
const frontendRoot = resolve(here, "..");

const ROW = {
  client_id: "c1",
  client_name: "Bob Example",
  opportunity_scored: false,
  opportunity_error: "snapshot could not be re-evaluated (ValidationError)",
};

test("TPO-SWALLOW-BOOKSCAN-1: an unscored row gets the 'Not scored: <reason>' label", () => {
  assert.equal(notScoredLabel(ROW), `${NOT_SCORED_PREFIX} ${ROW.opportunity_error}`);
});

test("TPO-SWALLOW-BOOKSCAN-1: an unscored row with no reason still says 'Not scored'", () => {
  const label = notScoredLabel({ client_id: "c2", opportunity_scored: false });
  assert.ok(label.startsWith(NOT_SCORED_PREFIX));
  assert.ok(label.length > NOT_SCORED_PREFIX.length + 1);
});

test("TPO-SWALLOW-BOOKSCAN-1: a scored row (or a missing row) gets no label", () => {
  assert.equal(notScoredLabel({ client_id: "c3", opportunity_scored: true }), null);
  assert.equal(notScoredLabel({ client_id: "c4" }), null);
  assert.equal(notScoredLabel(null), null);
  assert.equal(notScoredLabel(undefined), null);
});

const PAGES = [
  ["app/(v3)/book/page.tsx", "Book"],
  ["app/(v3)/desk/page.tsx", "Desk"],
  ["app/(app)/dashboard/page.tsx", "Dashboard"],
  ["app/(app)/clients/page.tsx", "Clients"],
];

for (const [rel, name] of PAGES) {
  test(`TPO-SWALLOW-BOOKSCAN-1: the ${name} page renders the Not-scored label on scan rows`, () => {
    const src = readFileSync(join(frontendRoot, rel), "utf8");
    assert.match(src, /from "@\/lib\/scan-unscored"/, `${rel} must import the Not-scored label`);
    const usesLabel =
      /notScoredLabel\s*\(/.test(src) ||
      /notScoredLabel[^\n]*\n[^\n]*\{[^}]*label\}/.test(src);
    assert.ok(usesLabel, `${rel} must compute the Not-scored label for its scan rows`);
    assert.match(
      src,
      /\{(?:label|notScored|scanUnscored\[c\.id\]|notScoredLabel\()/,
      `${rel} must render the Not-scored label in JSX`
    );
  });
}
