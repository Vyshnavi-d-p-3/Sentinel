# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### 2026-12-08 — honest evaluation and multi-worker hardening

#### Changed — evaluation

- **Replaced the fixture set with 41 fixtures built from real open-source history.**
  The previous 98 were generated: 73 came from a `range(73)` loop emitting the same
  two-line comment edit, and four had diffs indented before their `+`/`-` markers so
  the parser saw zero changed lines. Every new diff is verbatim `git diff` output
  against a pinned commit in one of ten public repositories. The 22 labeled fixtures
  are real fix commits applied in reverse, each citing the fix that justifies its
  label; 19 are real behaviour-preserving commits for false-positive measurement.
- **Added `eval/scripts/build_corpus.py` and `eval/corpus/manifest.json`.** The corpus
  is reproducible from upstream git history, and the builder refuses to emit a fixture
  whose labeled line is not on the new side of its own diff. `--verify` re-derives and
  compares against what is committed.
- **Removed `generate_realistic_fixtures.py` and `generate_synthetic_fixtures.py`.** The
  latter derived labels from the same hash function the mock gateway used to pick
  categories, so any eval run against it would have scored itself.
- **Stopped labeling `style` and `suggestion`.** Both are still scored and reported, but
  ground truth for them would have to be invented.

#### Fixed — the regression gate could not fail

- `eval/baselines/baseline.json` held all zeros with `model: pending_real_run`, and no
  F1 can drop below zero. The gate now refuses a placeholder baseline, refuses to
  compare a mock run against a real-LLM baseline or the reverse, and fails on a missing
  baseline unless `--save-baseline` is passed deliberately.
- Added `--min-support` (default 5): categories with fewer labeled examples are reported
  but not gated, because F1 over one or two labels is noise.
- The clean-PR false-positive rate is now gated alongside per-category F1.
- Split the gates: `baseline.mock.json` guards pipeline shape on every build;
  `baseline.json` guards quality and runs when `ANTHROPIC_API_KEY` is set.
- `consistency_check.py` now fails on diffs with no changed lines or with indentation
  before the `+`/`-` marker.

#### Fixed — production correctness

- **Per-repo settings are enforced.** `auto_review`, `daily_token_budget` and
  `per_pr_token_cap` were editable from the dashboard and read by nothing; the webhook
  path now loads them and passes `RepoLimits` into the orchestrator.
- **The daily budget resets daily.** It was a single counter cleared by a `reset_daily()`
  with no caller, so it only reset when the process restarted. Usage is keyed by UTC date.
- **Token counts come from the provider.** Cost was derived from `len(text)//4` split
  72/28. The gateway reads usage from the Anthropic and OpenAI responses, including cache
  tokens, and carries a `tokens_estimated` flag for the cases where it cannot.
- **Dashboard API key no longer ships to the browser.** It was read from
  `NEXT_PUBLIC_API_KEY`, which Next inlines into the client bundle. Calls now route
  through a server-side handler at `/api/proxy/*` that attaches `SENTINEL_API_KEY`.
- **`/health` hook was receiving HTML.** The `/health` rewrite was shadowed by the
  `/health` page. Removed both rewrites in favour of the proxy route.

#### Added — multi-worker support

- `PostgresGuardStore`: daily spend summed from `cost_ledger`, circuit-breaker events in
  a new `guard_failures` table, so replicas share one budget and one breaker.
- `PostgresDeliveryStore`: webhook deliveries claimed by INSERT against the
  `webhook_deliveries` primary key. `claim()` replaces the `has_seen()`/`mark_seen()`
  pair, which left a window for two workers to both run the same delivery.
- Alembic migration `0002_guard_and_delivery`.

#### Added — tests

Backend unit tests 124 → 174. New coverage for the LLM gateway (retry → fallback → raise,
usage extraction, prompt caps), the GitHub client (batch review and per-comment fallback),
pricing, atomic delivery claims, cost-guard day rollover and per-repo limits, and the
regression gate's own failure modes.

### Earlier unreleased work

- **Eval:** Replaced 100 mock-aligned `synth_pr_*.json` fixtures with 98 realistic `pr_*.json` files from `eval/scripts/generate_realistic_fixtures.py`; `is_clean` supported in fixtures; placeholder `eval/baselines/baseline.json` for CI gate. GitHub client posts inline comments via batch PR Review API with fallback. Added deploy templates (`Procfile`, `fly.toml`, `vercel.json`), `docs/GITHUB_APP_SETUP.md`, and expanded Playwright coverage (`e2e/pages.spec.ts`).

### 2026-04-24

- **Dev UX:** root `package.json` with `concurrently` — `npm run dev` runs API + dashboard; `package-lock.json` at repo root.
- **Dashboard:** `WATCHPACK_POLLING=true` in default `npm run dev` to avoid macOS `EMFILE` and bogus `/` 404; `dev:turbo` for optional Turbopack.
- **Docs:** `docs/TROUBLESHOOTING.md` (connectivity, Next 500, EMFILE), `docs/PUBLISHING_AND_BENCHMARK.md`, README Quick Start (Docker / one-terminal / two-terminal), `eval/README.md` hub, error hints when the API is unreachable.

### Added

- **Security middleware stack**
  - `RequestIDMiddleware` — propagates / generates `X-Request-ID` for log
    correlation.
  - `SecurityHeadersMiddleware` — adds `X-Content-Type-Options`,
    `X-Frame-Options`, `Referrer-Policy`, `Cross-Origin-Opener-Policy`,
    `Cross-Origin-Resource-Policy`, `Permissions-Policy`.
  - `BodySizeLimitMiddleware` — rejects requests larger than
    `MAX_REQUEST_BODY_BYTES` (default 2 MiB) with HTTP 413.
  - `AccessLogMiddleware` — one structured log line per request with stable
    request ID, latency, status, and client IP.
- **Optional API-key authentication** for `/api/v1/*` dashboard endpoints
  (`X-API-Key` or `Authorization: Bearer`).
- **Per-IP rate limiting** via `slowapi`: 120/min default, 60/min on the
  webhook, 10/min on the public preview endpoint.
- **Webhook idempotency** via an in-memory TTL-LRU keyed on
  `X-GitHub-Delivery` so retried deliveries don't duplicate work.
- **LLM call timeouts** (`LLM_CALL_TIMEOUT_SEC`, default 60s) and per-prompt
  size caps to prevent runaway cost.
- **Startup config validation** — refuses to boot in
  `ENVIRONMENT=production` without a webhook secret or LLM keys.
- **Structured JSON logs** when `SENTINEL_LOG_FORMAT=json`.
- **Liveness (`/livez`) and readiness (`/readyz`) probes** alongside the
  existing dependency `/health` endpoint.
- **Hardened Dockerfiles** — multi-stage builds for both backend and
  dashboard, non-root user, `tini` as PID 1, in-container `HEALTHCHECK`.
- **Production `next.config.mjs`** — `output: "standalone"`,
  `poweredByHeader: false`, security response headers.
- **Hardened `docker-compose.yml`** — env-file driven, healthchecks
  everywhere, dashboard service, internal/public networks.
- **Alembic baseline migration** (`0001_initial_schema`) covering all ORM
  models including the pgvector extension and ivfflat index.
- **Tooling**: `pyproject.toml` with ruff/mypy/pytest config, top-level
  `.pre-commit-config.yaml` with ruff + gitleaks.
- **Operator docs**: `SECURITY.md`, `CONTRIBUTING.md`, `.env.example`,
  expanded README "Deployment" and "Security" sections.

### Changed

- **CORS** is now method/header-explicit; `OPTIONS` handling stays
  permissive but `*` wildcards are gone.
- **Webhook router** acks GitHub `ping` events explicitly and now also
  accepts `reopened` PRs.
- **`/health` payload** includes the active `environment` so the dashboard
  can warn when the backend is in development mode.
- **Repo walker CLI** verifies every yielded path resolves under the repo
  root (defense-in-depth against bind-mount escape).

### Security

- Empty webhook bodies are now rejected with HTTP 400 (previously processed
  as zero-length signatures).
- Incoming `X-Request-ID` headers are validated (alphanum / `-_`, ≤ 64
  chars) before being echoed in logs to prevent header-injection.
- Secrets in `app.config.Settings` are no longer included in the
  `/api/v1/config` response — only their `has_*` boolean status.

## [0.1.0] - 2026-04-14

Initial scaffolding: FastAPI backend, Next.js 14 dashboard, hybrid retrieval
(BM25 + pgvector with RRF fusion), 4-step agentic review pipeline, hand-labeled
98-PR (default) evaluation harness with per-category P/R/F1 and CI regression gate.
