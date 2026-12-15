# TPO-MONEY-SILENT-DEFAULT-2 - review round 1 report

Lane: agent/corporal-qwen/8013b2ca on UnicornCommander/Tax-Planning-Ops, reset to the
reviewed head c8043285 (it already was). One commit per review item, on top:

- 9a0cbc9 TPO-MSD2-R1-1: main.py registers an app-level exception handler for
  TaxBracketConfigError: 409 with the key-naming message as JSON detail, so no compute
  route (analysis, corporate, plans POST/PATCH, propose-plan, scan-book, matrix) 500s
  on a stored partial override. The admin PUT write gate is untouched (its route-local
  ValueError catch still answers 422 first). stream.py: a late raise after the SSE body
  opened is caught in body() and emitted as a terminal error event with the message.
  HTTP tests drive the REAL analysis and scan-book routes over a stored partial row
  (fake session; resolve_bracket_set hands back the partial override) and assert 409
  with the missing key names.
- c675e42 TPO-MSD2-R1-2: parseM1AdjustmentCents checks the raw text against a strict
  pattern BEFORE any conversion: [+-]? then optional leading $, then digits or
  correctly grouped d{1,3}(,ddd)+, then optional .d{1,2}; anything else is null.
  New null cases: "1,20", "12 34", "0x10", "0b101", "1e3", "5$", "1,2,3", "1.005".
  "1,200.00" -> 120000 and "$1,200" -> 120000 still pass.
- 191a4fe TPO-MSD2-R1-3: the saveM1 catch shows the backend 422 (pydantic detail array
  or string detail) in the existing m1Error inline instead of ignoring it. The format.ts
  em dash became a colon inside the doc comment rewritten by the R1-2 commit (no em
  dash left in format.ts; page.tsx keeps its pre-existing legacy em dashes, untouched).

Verification (all after the final commit):
- backend (py3.12 uv venv): ruff check app tests scripts PASS; mypy app PASS (154 files);
  pytest: 753 passed, 129 skipped (integration; no Postgres here, same as CI's plain step);
  mcp/test_server.py 10 passed; check_alembic_heads: 1 head.
- frontend: npm run lint PASS; node:test CI set (48 tests) 48 passed - the local node
  22.22 build lacks --experimental-strip-types (ERR_NO_TYPESCRIPT), so tests ran through
  `npx -y tsx --test`; CI's stock Node 22 strips types natively. tsc --noEmit PASS;
  npm run build PASS.

Left / notes:
- Review 5190 in full could not be fetched from this lane (Forgejo API 403 without a
  token); I worked from the three items quoted in the review notes.
- Integration (Postgres/RLS) steps not runnable here; CI runs them.
- Aaron decides nothing new; no scope beyond the three items was touched.
