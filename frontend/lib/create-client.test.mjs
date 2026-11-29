import assert from "node:assert/strict";
import test from "node:test";
import {
  validateNewClient,
  buildClientPayload,
  createClientErrorMessage,
  FILING_STATUSES,
  EMPTY_NEW_CLIENT_FORM,
} from "./create-client.ts";

const valid = { display_name: "Marcus Webb", filing_status_default: "single", primary_state: "ca" };

test("a complete form is valid", () => {
  assert.deepEqual(validateNewClient(valid), {});
});

test("blank or whitespace-only name is rejected", () => {
  assert.ok(validateNewClient({ ...valid, display_name: "" }).display_name);
  assert.ok(validateNewClient({ ...valid, display_name: "   " }).display_name);
});

test("name over 255 chars is rejected, 255 is accepted", () => {
  assert.ok(validateNewClient({ ...valid, display_name: "a".repeat(256) }).display_name);
  assert.equal(validateNewClient({ ...valid, display_name: "a".repeat(255) }).display_name, undefined);
});

test("filing status must be one the schema accepts", () => {
  for (const f of FILING_STATUSES) {
    assert.equal(validateNewClient({ ...valid, filing_status_default: f.value }).filing_status_default, undefined);
  }
  assert.ok(validateNewClient({ ...valid, filing_status_default: "nope" }).filing_status_default);
  assert.ok(validateNewClient({ ...valid, filing_status_default: "" }).filing_status_default);
});

test("state is optional but must be two letters when present", () => {
  assert.equal(validateNewClient({ ...valid, primary_state: "" }).primary_state, undefined);
  assert.equal(validateNewClient({ ...valid, primary_state: "   " }).primary_state, undefined);
  assert.equal(validateNewClient({ ...valid, primary_state: "CA" }).primary_state, undefined);
  assert.equal(validateNewClient({ ...valid, primary_state: "ca" }).primary_state, undefined);
  assert.ok(validateNewClient({ ...valid, primary_state: "CAL" }).primary_state);
  assert.ok(validateNewClient({ ...valid, primary_state: "C1" }).primary_state);
});

test("buildClientPayload trims the name, uppercases the state, nulls a blank state", () => {
  assert.deepEqual(buildClientPayload({ ...valid, display_name: "  Marcus Webb  ", primary_state: "ca" }), {
    display_name: "Marcus Webb",
    filing_status_default: "single",
    primary_state: "CA",
  });
  assert.deepEqual(buildClientPayload({ ...valid, primary_state: "  " }), {
    display_name: "Marcus Webb",
    filing_status_default: "single",
    primary_state: null,
  });
});

test("the empty form defaults filing status to single and is otherwise blank", () => {
  assert.equal(EMPTY_NEW_CLIENT_FORM.filing_status_default, "single");
  assert.equal(EMPTY_NEW_CLIENT_FORM.display_name, "");
  assert.equal(EMPTY_NEW_CLIENT_FORM.primary_state, "");
});

const axiosLike = (status, data) => ({ isAxiosError: true, message: `Request failed with status code ${status}`, response: { status, data } });

test("a 403 tells the user to ask an owner or admin", () => {
  assert.equal(
    createClientErrorMessage(axiosLike(403, { detail: "Forbidden" })),
    "You do not have permission to add clients. Ask an owner or admin of your firm.",
  );
});

test("5xx and network failures say the client was not saved", () => {
  const notSaved = "The client was not saved. Try again.";
  assert.equal(createClientErrorMessage(axiosLike(500, { detail: "boom" })), notSaved);
  assert.equal(createClientErrorMessage(axiosLike(503, undefined)), notSaved);
  assert.equal(createClientErrorMessage({ isAxiosError: true, message: "Network Error" }), notSaved);
  assert.equal(createClientErrorMessage(new Error("Network Error")), notSaved);
});

test("other 4xx show a plain string detail, else the generic line", () => {
  assert.equal(createClientErrorMessage(axiosLike(400, { detail: "Name is required." })), "Name is required.");
  assert.equal(createClientErrorMessage(axiosLike(422, { detail: [{ msg: "field required" }] })), "The client was not saved. Try again.");
});
