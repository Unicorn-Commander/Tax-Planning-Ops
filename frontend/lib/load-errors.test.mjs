import assert from "node:assert/strict";
import test from "node:test";
import {
  DEADLINE_UNAVAILABLE,
  MEMO_SAVE_FAILED_LABEL,
  MEMO_SAVE_RETRY_LABEL,
  PRESENT_MEMO_LOAD_ERROR,
  SIGN_OFF_QUEUE_ERROR,
  deadlineCellText,
  deskHeadline,
  memoSaveStateAfterPutFailure,
  presentHeadline,
} from "./load-errors.ts";

test("TPO-SILENT-1: a failed /memos/pending fetch shows the error line, not the all-clear headline", () => {
  const text = deskHeadline({ memosFailed: true, unfunded: 0, queueCount: 0, quarter: 4 });
  assert.equal(text, SIGN_OFF_QUEUE_ERROR);
  assert.ok(!text.includes("The book is current"));
});

test("TPO-SILENT-1: a successful empty load keeps today's all-clear headline", () => {
  const text = deskHeadline({ memosFailed: false, unfunded: 0, queueCount: 0, quarter: 4 });
  assert.match(text, /^The book is current\./);
  assert.match(text, /0 items on your desk\./);
});

test("TPO-SILENT-1: unfunded estimates keep the due-headline when the fetch succeeded", () => {
  const text = deskHeadline({ memosFailed: false, unfunded: 2, queueCount: 1, quarter: 1 });
  assert.match(text, /^Q1 estimates are due\./);
  assert.match(text, /1 item need your signature\./);
});

test("TPO-SILENT-2: a failed statutory-deadlines fetch shows 'deadline unavailable' in the cell", () => {
  assert.equal(deadlineCellText(true), DEADLINE_UNAVAILABLE);
});

test("TPO-SILENT-2: a successful load keeps today's dash for a contract with no deadline", () => {
  assert.equal(deadlineCellText(false), null);
});

test("TPO-SILENT-4: a failed draft save lands in the failed state, not idle", () => {
  assert.equal(memoSaveStateAfterPutFailure(), "failed");
});

test("TPO-SILENT-4: the failed state's label says the save failed and offers retry", () => {
  assert.match(MEMO_SAVE_FAILED_LABEL, /save failed/i);
  assert.match(MEMO_SAVE_RETRY_LABEL, /retry/i);
});

test("TPO-SILENT-5: a failed memo fetch shows the load error, not the sign prompt", () => {
  const text = presentHeadline(true);
  assert.equal(text, PRESENT_MEMO_LOAD_ERROR);
  assert.ok(!text.includes("Sign the memo"));
});

test("TPO-SILENT-5: a successful load with nothing signed keeps the sign prompt", () => {
  assert.equal(presentHeadline(false), "Sign the memo to present it.");
});
