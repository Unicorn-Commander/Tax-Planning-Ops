# TPO-FK-1: test fakes answer the parent lookup (Round 3 send-back)

## What was wrong

Round 3 send-back: the RLS-scoped parent lookups added to the services in
Round 1 (`db.get(Client)`, `db.get(ClientTaxYear)`, `db.get(ClientStrategy)`
before the child insert) broke the DB-less fakes used by the plain-`pytest`
CI step. `_FakeDb` and `FakeSession` had no `get()` method, so the new
lookup raised `AttributeError` (or returned `None` and the guarded service
404'd) where the tests expected success. 9 plain-pytest failures.

Additionally, the FK-1 integration test file's `seed` fixture used a single
connection for both the wipe and the seed. Because `workspaces` has a
`cmd=ALL` self-isolation RLS policy (`id = current_workspace_id()`), once
the GUC was set to workspace B, re-inserting workspace A's `workspaces`
row was blocked (`new row violates row-level security policy`).

## What changed

All three files are **test-only** changes. Service code and route code are
untouched (approved in Rounds 1-2).

### `backend/tests/test_ao_link_verification.py`

`_FakeDb.get` now returns a `SimpleNamespace` stub for `ClientTaxYear` when
no explicit row is set. The `post_entity` route does an RLS-scoped parent
lookup (`db.get(ClientTaxYear, ...)`) before the AO verify, so a fake db
with no rows must still answer it. The test asserts the 403 (AO verify
refused), which fires *after* the lookup.

### `backend/tests/helpers/upload_harness.py`

`FakeSession.get` answers the upload path's `ClientTaxYear` parent lookup
from `_added` when present, otherwise returns a minimal `ClientTaxYear(id=pk)`
stub. This is a DB-less harness — the FK guard must not fire, so the lookup
must succeed. Added `ClientTaxYear` to the import.

### `backend/tests/test_fk1_foreign_parent.py`

Two fixes:

1. **Seed fixture split**: the wipe now runs on a dedicated connection
   (`wipe_session`) with the GUC set per workspace, then that connection is
   closed. The seed runs on a separate connection (`seed_session`) with the
   GUC bound to A then B. This avoids the `cmd=ALL` policy blocking
   re-insert of A's `workspaces` row once the GUC has been set to B.

2. **Teardown cleanup**: `session_a` teardown now deletes this file's own
   rows (both workspaces, per workspace) after each test. CI runs this file
   before `test_rls_integration`, whose "workspace B sees zero clients"
   assertion assumes a clean slate. The app role has no DELETE policy on
   `workspaces`, so the two idempotent `workspaces` rows are left (harmless:
   the rls test re-inserts them `ON CONFLICT DO NOTHING` and counts only
   `client`).

## Verification

| Check | Result |
|---|---|
| `python -m pytest -q` (plain, no DB) | **618 passed, 102 skipped** |
| `python -m pytest -m integration -q` (fresh scratch DB) | **83 passed, 22 skipped** |
| `ruff check app tests scripts` | **All checks passed!** |
| `mypy app` | **Success: no issues found in 150 source files** |
| RED: FK-1 integration vs main's service code (no guard) | **9 failed, 6 passed** (expected — the guard is what makes them pass) |

### RED check detail

Checked out `95f8d9e` (main) service + api code, ran FK-1 integration tests:

```
FAILED test_profile_foreign_client_lookup_error_no_row
FAILED test_entity_foreign_tax_year_lookup_error_no_row
FAILED test_tax_year_foreign_client_lookup_error_no_row
FAILED test_form1040_foreign_tax_year_lookup_error_no_row
FAILED test_task_foreign_strategy_lookup_error_no_row
FAILED test_realized_foreign_strategy_lookup_error_no_row
FAILED test_route_post_entity_lookup_error_is_404
FAILED test_route_post_tax_year_lookup_error_is_404
FAILED test_route_post_form1040_lookup_error_is_404
==================== 9 failed, 6 passed, 1 warning in 2.26s =====================
```

The 6 that still pass are the "own parent succeeds" and route-200 cases,
which don't depend on the guard. The 9 that fail are exactly the
"foreign parent must 404" cases — confirming the tests are RED without the
service guard.

### Known limitation (pre-existing, not introduced here)

`test_workspace_membership_lock.py::test_c4_*` and `test_c5_*` use fixed
invitation token strings. Their SHA-256 hashes collide on the global
`uq_workspace_invitation_token_hash` unique constraint, so a **second**
full integration run on a **shared** database will fail those two tests.
This is a pre-existing property of those tests (they use fixed tokens) and
does not affect CI, which uses a fresh database per run. The FK-1 file's
teardown cannot clean `workspace_invitation` (the app role has no access to
that table), and the collision is out of scope for this task.

## Files changed

| File | Lines | What |
|---|---|---|
| `backend/tests/test_ao_link_verification.py` | +12/-2 | `_FakeDb.get` returns `ClientTaxYear` stub |
| `backend/tests/helpers/upload_harness.py` | +19/-1 | `FakeSession.get` for `ClientTaxYear` |
| `backend/tests/test_fk1_foreign_parent.py` | +81/-22 | Seed split (wipe/seed connections) + teardown cleanup |

## Commits

```
153db18 TPO-FK-1: test fakes answer the parent lookup
a5a91a6 TPO-FK-1: drive the FK-1 tests on the repo integration pattern
190e834 TPO-FK-1: refuse foreign-workspace parent IDs with 404 before child insert
```
