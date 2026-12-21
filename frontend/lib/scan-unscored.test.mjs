import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  NOT_SCORED_PREFIX,
  ScanUnscoredMark,
  notScoredLabel,
} from "./scan-unscored.ts";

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

// Real render tests (Kit F454 T1): render the row label component itself,
// not a regex over page source, so "renders the label" means visible text.

test("TPO-SWALLOW-BOOKSCAN-1 render: an unscored row shows visible 'Not scored' text", () => {
  const html = renderToStaticMarkup(createElement(ScanUnscoredMark, { row: ROW }));
  assert.match(html, /^<span/);
  assert.ok(html.includes(`${NOT_SCORED_PREFIX} snapshot could not be re-evaluated`));
  assert.ok(html.includes("</span>"));
});

test("TPO-SWALLOW-BOOKSCAN-1 render: an unscored row with no reason still renders 'Not scored'", () => {
  const html = renderToStaticMarkup(
    createElement(ScanUnscoredMark, { row: { client_id: "c2", opportunity_scored: false } })
  );
  assert.ok(html.includes(NOT_SCORED_PREFIX));
});

test("TPO-SWALLOW-BOOKSCAN-1 render: a scored row renders no Not-scored text", () => {
  assert.equal(
    renderToStaticMarkup(
      createElement(ScanUnscoredMark, { row: { client_id: "c3", opportunity_scored: true } })
    ),
    ""
  );
  assert.equal(renderToStaticMarkup(createElement(ScanUnscoredMark, {})), "");
});

test("TPO-SWALLOW-BOOKSCAN-1 render: a precomputed label prop also renders", () => {
  const html = renderToStaticMarkup(
    createElement(ScanUnscoredMark, { label: `${NOT_SCORED_PREFIX} no bracket config` })
  );
  assert.ok(html.includes(`${NOT_SCORED_PREFIX} no bracket config`));
});

const PAGES = [
  ["app/(v3)/book/page.tsx", "Book"],
  ["app/(v3)/desk/page.tsx", "Desk"],
  ["app/(app)/dashboard/page.tsx", "Dashboard"],
  ["app/(app)/clients/page.tsx", "Clients"],
];

for (const [rel, name] of PAGES) {
  test(`TPO-SWALLOW-BOOKSCAN-1: the ${name} page renders the Not-scored mark on scan rows`, () => {
    const src = readFileSync(join(frontendRoot, rel), "utf8");
    assert.match(src, /from "@\/lib\/scan-unscored"/, `${rel} must import the Not-scored lib`);
    assert.match(
      src,
      /import\s*\{[^}]*ScanUnscoredMark[^}]*\}\s*from\s*"@\/lib\/scan-unscored"/,
      `${rel} must import the ScanUnscoredMark component`
    );
    assert.match(
      src,
      /<ScanUnscoredMark\s+(row|label)=/,
      `${rel} must render <ScanUnscoredMark> with the row or its label`
    );
  });
}
