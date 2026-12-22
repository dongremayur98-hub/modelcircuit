# ModelCircuit Project Status

Last updated: 2026-12-19 · Commit: `c3bc194` (+ Phase 0 docs, uncommitted)

## Current phase

**Phase 0: Requirements, architecture, API contracts, database design.** Written after the fact,
because an MVP was built first (see [DEVIATIONS.md](DEVIATIONS.md)).

Next: the user reviews the Phase 0 docs → decisions in DEVIATIONS §2 are made → the existing
phases are re-checked against their acceptance criteria → Phase 7.

## Phase 0 documents

| Document | Contents | Status |
|---|---|---|
| [ENGINEERING_PLAN.md](ENGINEERING_PLAN.md) | Requirements, architecture, lifecycle, Redis, adapters, routing/budget algorithms, security, retry matrix, testing, structure, milestones, risks, design decisions | Draft, awaiting review |
| [API_CONTRACTS.md](API_CONTRACTS.md) | Public endpoints, errors, streaming, timeouts, internal interfaces | Draft, awaiting review |
| [DATABASE.md](DATABASE.md) | Schema, ERD, transactions, tenant isolation, concurrent budgets, migrations | Draft, awaiting review |
| [DEVIATIONS.md](DEVIATIONS.md) | As-built vs plan, defects found | Draft, awaiting review |

## Phase status

Legend: ✅ meets acceptance criteria · 🟡 partly built, not yet accepted · ⬜ not started.
Nothing is ✅ until it has been re-reviewed against the criteria in ENGINEERING_PLAN §14.

| Phase | Deliverable | Status | Notes |
|---|---|---|---|
| 0 | Requirements, architecture, contracts, DB design | 🟡 | Drafts written; awaiting review |
| 1 | FastAPI foundation, configuration | 🟡 | App factory, settings, JSON logs, request IDs, errors in OpenAI format. Health paths differ from plan (D1) |
| 2 | First provider end-to-end (OpenAI) | 🟡 | Mock-tested, incl. streaming. **Not verified against the real API** |
| 3 | Second provider, normalized responses (Gemini) | 🟡 | Mock-tested translation. **Not verified against the real API.** F11 open |
| 4 | PostgreSQL, SQLAlchemy, migrations | 🟡 | 3 of 12 planned tables; migration 0001 applied locally |
| 5 | API key auth, multi-tenancy | 🟡 | Hashed keys, Redis cache, revocation column. No revoke tooling (F9); F6 open |
| 6 | Model routing, rate limiting | 🟡 | Static YAML aliases; RPM only, fails open (D4, F4) |
| 7 | Budget reservation, usage reconciliation | 🟡 | Built 2026-12-22: monthly per-tenant budget, atomic reserve → settle/release, expiry sweeper, cost on usage rows, 402/503. Prices unverified (F10). Not built: `request_logs`, per-attempt usage rows, batching (F7), usage/budget read API |
| 8 | Retries, timeouts, fallback | 🟡 | Bounded retries with jitter, timeouts. F1 (unsafe retries) open; no fallback, no circuit breaker |
| 9 | Metrics, tracing, dashboards | ⬜ | Only structured logs + request IDs |
| 10 | Docker, CI, load testing | 🟡 | Dockerfile + Compose (unverified locally, no Docker on dev Mac), GitHub Actions CI green. No load tests |

## Test results (measured)

Run on 2026-12-19, local Mac, commit `c3bc194`:

```
uv run pytest -q     → 37 passed in 1.02s   (before Phase 7; now 50 passed, see below)
uv run ruff check .  → All checks passed!
uv run mypy src      → Success: no issues found in 28 source files
```

Tests use SQLite, fakeredis and respx-mocked providers. No integration tests against real
PostgreSQL/Redis yet. No paid provider calls have ever been made. No load tests have been run,
so no performance numbers exist.

Phase 7 (2026-12-22): 50 tests pass; ruff, ruff format and mypy clean. On a scratch real Postgres 16
database: migration 0002 upgrade → downgrade → upgrade works, and 200 concurrent reservations of
1,000 against a 10,000 budget gave exactly 10 successes and `reserved_micros = 10000`.

Manual check (from an earlier session): end-to-end request against a local mock OpenAI upstream
with brew Postgres + Redis worked.

## Known limitations

See [DEVIATIONS.md §3](DEVIATIONS.md#3-defects-and-limitations-found-in-review) for the full list
(F1–F15). Most important:

1. **F1:** some retries can repeat a request the provider already processed.
2. **F2:** no budgets: spending is unlimited.
3. **F3/F4:** rate limiting is RPM-only and fails open.
4. **F10:** real provider calls are unverified.

## Decisions log

| Date | Decision | By |
|---|---|---|
| 2026-12-19 | Local dev uses Homebrew Postgres 16 + Redis (no Docker on this Mac) | User |
| 2026-12-22 | Start Phase 7 before the P2 re-gate of phases 1–6 and before D1–D7 review | User |
| 2026-12-22 | D1: `/health`, `/ready` canonical, `z` aliases kept | User |
| 2026-12-22 | D4: rate limiter configurable, default fail closed | User |
| 2026-12-22 | Budgets mandatory for every tenant, default $10/month via `MC_DEFAULT_MONTHLY_BUDGET_USD` | User |
| — | D2, D3, D5, D6, D7 in DEVIATIONS §2 | Pending user review |
