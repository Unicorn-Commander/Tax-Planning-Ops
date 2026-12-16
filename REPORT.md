# TPO-MONEY-SILENT-DEFAULT-2 - round 3 report (review 5206 items F-1..F-4)

Branch agent/corporal-qwen/8013b2ca, on top of the wip 6253e76, in Kit's
order, one commit per step, tests first:

- 113a366 tests: new tests/test_auxiliary_ltcg_quarterly_gates.py; the
  14 gate tests were confirmed red on the pre-fix code for the right
  reasons (422-vs-409, KeyError, silent accept) before any fix.
- 3f90eb1 F-1 + P1-B: find_auxiliary_problems now calls _check_ltcg_row
  on every row and refuses a missing ltcg_brackets key or an empty list
  (empty = the form1040 silent 0% LTCG tax); write gate, read gate and
  audit script share it. _auxiliary_from_json: no .get default.
- be879ab F-2: qbi must be an object and qbi.limit_rate a finite rate
  in [0,1] when present; junk raises TaxBracketConfigError (422 PUT,
  409 read) not InvalidOperation/ValidationError 500s. Malformed ltcg
  rows can no longer reach RateBracket(**row).
- 6e75db1 F-3: checker requires safe_harbor.{current_year_rate,
  prior_year_rate, high_agi_prior_year_rate (multiplier, 110% ok),
  high_agi_threshold_cents} and exactly four ISO quarterly_due_dates;
  services/quarterly.py validates before indexing, partial row = 409
  not KeyError 500.
- 00b503a F-4: api/scenarios.py re-raises TaxBracketConfigError before
  its ValueError catch on /scenario and /emr-sweep: 409, not 422.
- 2e151c7 ruff import-block fix in the new test file.

Verification (py3.12 venv, all after the final commit):
- pytest 768 passed, 129 skipped (integration needs Postgres, none in
  this jail); ruff check app tests scripts PASS; mypy app PASS (154
  files); check_alembic_heads: 1 head.
- No .forgejo/workflows exist, nothing to register; no frontend files
  changed this round, so no npm/tsc run. No em dash added.

Left / notes:
- F-5/F-6 listed as not required; left as is.
- Legacy rows are still never rewritten (audit script only); a stored
  row missing safe_harbor now refuses quarterly compute with 409 until
  a complete PUT lands - intended fail-loud, worth naming in the PR.
- Nothing for Aaron to decide beyond merging; dispatcher pushes.
