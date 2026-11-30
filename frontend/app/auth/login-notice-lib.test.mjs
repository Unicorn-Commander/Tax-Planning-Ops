import assert from "node:assert/strict";
import test from "node:test";
import { SIGN_IN_EXPIRED_NOTICE, signInNotice } from "./login-notice-lib.ts";

test("notice shows when auth_error=state is present", () => {
  assert.equal(signInNotice({ auth_error: "state" }), SIGN_IN_EXPIRED_NOTICE);
});

test("no notice without the param", () => {
  assert.equal(signInNotice({}), null);
  assert.equal(signInNotice(undefined), null);
});

test("an empty auth_error value is not a present notice", () => {
  assert.equal(signInNotice({ auth_error: "" }), null);
});

test("a repeated param still shows the notice", () => {
  assert.equal(
    signInNotice({ auth_error: ["state", "state"] }),
    SIGN_IN_EXPIRED_NOTICE,
  );
});

test("the notice text is the agreed sentence", () => {
  assert.equal(SIGN_IN_EXPIRED_NOTICE, "Your sign-in expired. Please try again.");
});
