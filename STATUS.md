# STATUS — Sentinel (P12)

Mirrors the P12 section of `claude/MASTER.md` in the Personal Projects board.

- **Stage:** core loop done; evaluation rebuilt on real data; production hardening landed
- **Last update:** 2026-12-08
- **Branch:** `p12-production`

## Done so far

### 2026-12-08 — evaluation rebuilt on real defects

The September audit's open items were the whole point of P12, and all of them
traced back to one thing: the numbers were not measurable.

- **Audited the old fixture set and replaced it.** 73 of the previous 98 fixtures
  came from a `for i in range(73)` loop emitting the same two-line comment edit
  with a different integer. Four more had diffs indented before their `+`/`-`
  markers, so the parser read them as context and reported zero changed lines —
  including the flagship SQL-injection fixture. Measured before replacement:
  strict overall F1 0.099, clean-PR false-positive rate 100%, 23 ground-truth
  labels in total.
- **Built a new corpus from real open-source history.** 41 fixtures, every diff
  verbatim from `git diff` against a pinned commit in one of ten public repos
  (flask, werkzeug, jinja, requests, urllib3, starlette, fastapi, express,
  body-parser, axios). 22 labeled fixtures are real fix commits applied in
  reverse, so the reviewed code contains the defect as it shipped, and each
  carries the fix commit's URL as the basis for its label. 19 are real
  behaviour-preserving commits for false-positive measurement. Category split:
  security 10, bug 7, performance 5.
- **Made labels verifiable rather than asserted.** `eval/scripts/build_corpus.py`
  rebuilds the whole corpus from `eval/corpus/manifest.json` and refuses to emit
  a fixture whose labeled line is not present on the new side of its own diff.
  `--verify` re-derives the fixtures and diffs them against what is committed.
- **Stopped labeling style and suggestion.** Whether a real diff deserves a style
  note is house convention, not ground truth. Both categories are still scored
  and reported; they have no invented labels behind them.
- **Fixed the gate so it can fail.** It previously compared against an all-zero
  `pending_real_run` placeholder, and no F1 can drop below zero. The runner now
  refuses a placeholder baseline, refuses to compare a mock run against a
  real-LLM baseline or the reverse, skips categories below `--min-support`
  (default 5), and gates the clean-PR false-positive rate as well as F1.
  A missing baseline is a failure unless `--save-baseline` is passed deliberately.
- **Split the gates.** `baseline.mock.json` is a plumbing guard that runs every
  build; `baseline.json` is the quality gate and runs when `ANTHROPIC_API_KEY`
  is configured.
- **Taught `consistency_check.py` the malformed-diff failure mode**, so the class
  of bug that silently disabled four fixtures fails CI instead of scoring as a miss.

### 2026-12-08 — production hardening

- **Per-repo settings are now enforced.** `auto_review`, `daily_token_budget` and
  `per_pr_token_cap` were stored on `repos`, editable from the dashboard, and
  read by nothing. The webhook path reads them and passes `RepoLimits` into the
  orchestrator; turning auto-review off now actually stops reviews.
- **The daily budget is daily.** It was a single counter cleared by a
  `reset_daily()` that had no caller anywhere, making it a since-process-start
  budget. Usage is now keyed by UTC date and rolls over on its own.
- **Guard state can be shared.** `PostgresGuardStore` sums the day's spend from
  `cost_ledger` (already the ledger of record) and records circuit-breaker events
  in a new `guard_failures` table, so replicas share one budget and one breaker
  instead of each getting a full allowance. `InMemoryGuardStore` remains the
  default for single-worker and test use. Both read paths fail open on a database
  error: refusing every review because a query failed is a worse outage than
  overspending.
- **Webhook idempotency is atomic and shared.** `has_seen()` + `mark_seen()` left
  a window where two concurrent deliveries both saw "unseen" and both ran the
  pipeline. One `claim()` call replaces them, backed by an INSERT against the
  `webhook_deliveries` primary key, falling back in-process if the database is
  unreachable so deliveries are never silently dropped.
- **Token counts are measured, not inferred.** Every cost figure came from a
  `len(text)//4` heuristic split 72/28. The gateway now reads usage from the
  provider response (including cache tokens) and carries a `tokens_estimated`
  flag so anything presenting these as money can say which one it is.
- **Dashboard API key no longer ships to the browser.** It was read from
  `NEXT_PUBLIC_API_KEY`, which Next inlines into the client bundle at build time.
  Backend calls now route through a server-side handler at `/api/proxy/*` that
  attaches `SENTINEL_API_KEY`. This also fixed a live bug: the `/health` rewrite
  was shadowed by the `/health` page, so that hook was receiving HTML.
- **Alembic migration `0002_guard_and_delivery`** adds the two new tables.

## Measured 2026-12-08

Cloud workspace, Python 3.13, no Postgres, no provider keys.

- Backend unit tests: **174 passed** (was 124). New suites cover the LLM gateway's
  retry → fallback → raise path and usage extraction, the GitHub client's batch
  review and per-comment fallback, pricing, atomic delivery claims, the cost
  guard's day rollover and per-repo limits, and the regression gate's own failure
  modes.
- `ruff check .` clean under the pinned config.
- Dashboard: `tsc --noEmit` clean, `next lint` clean, production build succeeds.
- Fixture corpus: `build_corpus.py` emits 41/41; `consistency_check.py` reports
  41 seen, 41 valid, 22 labels, and fails a deliberately malformed diff (exit 1).
- Mock-mode eval on the new corpus: strict overall F1 **0.190**, soft **0.254**,
  clean-PR FP rate **100%**. These describe the mock stub, which comments on every
  file it reviews — they are not review-quality numbers.
- **Gate verification:** with `_select_files_to_review` deliberately broken so no
  file is reviewed, the gate reported regressions in all three supported
  categories and exited **2**; restored, it exited **0**.
- Proxy verified against a live backend and a production dashboard build: the
  authenticated endpoint returns 200 through `/api/proxy/`, the API key appears in
  zero client bundles and zero bytes of served HTML, `/health` still renders the
  page as HTML, and a traversal attempt is rejected.

## Not done / next

- **No real-LLM baseline yet.** `eval/baselines/baseline.json` is still the
  placeholder, and the quality gate correctly refuses to run against it. One
  `--no-mock` run with a provider key, committed, arms it. **No quality number
  should be published before that.**
- **Docker images not built here** (registries unreachable from this workspace);
  CI builds them.
- **Playwright browsers could not be downloaded here**, so dashboard e2e runs in
  CI only.
- **Postgres-backed guard and delivery stores are not integration-tested** — no
  database in this workspace. The in-memory implementations are covered; the
  Postgres ones need a run against the CI Postgres service.
- The webhook's auto-review branch is wired and lint/type-checked but has no
  dedicated test; the orchestrator's limit handling underneath it does.
- Second annotator on a held-out slice before any accuracy claim.
- Cross-file defects: every fixture touches one file, so the cross-reference step
  is exercised but never tested against a defect that spans files.

## Open questions

- Which model to commit as the published baseline — Sonnet by default, or record
  both Sonnet and GPT-4o for comparison?
- Should the clean-PR false-positive gate have its own threshold rather than
  sharing `--threshold` with F1?

## Demo command

```bash
docker compose up --build            # Postgres + API + dashboard
curl -fsS http://localhost:8000/livez
python eval/scripts/consistency_check.py --fixtures eval/fixtures
python eval/scripts/eval_runner.py --fixtures eval/fixtures \
  --baseline eval/baselines/baseline.mock.json --output eval/results.mock.json --gate
cd backend && pytest tests/unit -q
```
