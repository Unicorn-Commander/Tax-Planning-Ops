import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, extname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "..");
const patternFile = join(here, "retired-pricing.json");

const EXTENSIONS = new Set([
  ".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".json", ".html", ".md", ".jinja", ".j2", ".txt",
]);
const SKIP_DIRS = new Set(["node_modules", "dist", "build", ".next", "coverage", "test", "tests", "__tests__"]);
const BUNDLE_DIRS = ["dist", "build"];

function collect(dir, skipDirs, out) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      if (!skipDirs.has(entry.name)) collect(full, skipDirs, out);
    } else if (entry.isFile() && EXTENSIONS.has(extname(entry.name).toLowerCase())) {
      out.push(full);
    }
  }
  return out;
}

function loadPatterns() {
  const raw = JSON.parse(readFileSync(patternFile, "utf8"));
  assert.ok(Array.isArray(raw) && raw.length > 0, `${patternFile} must hold a non-empty list`);
  return raw.map((entry, i) => {
    assert.ok(typeof entry.pattern === "string" && entry.pattern.length > 0, `entry ${i} lacks a pattern`);
    return { regex: new RegExp(entry.pattern), why: entry.why || "" };
  });
}

function hitsIn(file, patterns) {
  const lines = readFileSync(file, "utf8").split("\n");
  const hits = [];
  lines.forEach((line, i) => {
    for (const { regex } of patterns) {
      const m = line.match(regex);
      if (m) hits.push(`${relative(root, file)}:${i + 1}:${m[0]}`);
    }
  });
  return hits;
}

test("no retired price or plan name appears in customer-facing text", () => {
  const patterns = loadPatterns();
  const files = collect(root, SKIP_DIRS, []).filter((f) => resolve(f) !== resolve(patternFile));
  console.log(`retired-pricing guard: scanned ${files.length} files under frontend/ with ${patterns.length} patterns`);
  const hits = files.flatMap((file) => hitsIn(file, patterns));
  assert.deepEqual(hits, [], `retired price/plan name found:\n${hits.join("\n")}`);
});

test("a built bundle (dist or build), if present, carries no retired price or plan name", () => {
  const patterns = loadPatterns();
  const present = BUNDLE_DIRS.filter((d) => {
    const full = join(root, d);
    return existsSync(full) && statSync(full).isDirectory();
  });
  if (present.length === 0) {
    console.log(`retired-pricing guard: SKIP - no dist/ or build/ directory exists at test time; bundle scan skipped`);
    return;
  }
  const hits = present
    .flatMap((d) => collect(join(root, d), new Set(), []))
    .flatMap((file) => hitsIn(file, patterns));
  assert.deepEqual(hits, [], `retired price/plan name found in built bundle:\n${hits.join("\n")}`);
});