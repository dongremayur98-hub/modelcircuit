# Database Design

Status: **Draft for review**. Built today: `tenants`, `api_keys`, `usage_records` (migration
`0001`). Everything else is planned.

## 1. Principles

- **PostgreSQL is the source of truth** for tenants, keys, catalogue, budgets and usage. Redis
  holds only caches and short-lived counters that can be rebuilt.
- **Money is an integer**: `BIGINT` micro-USD (`1 USD = 1_000_000`). Never floats.
- **Prices are stored per million tokens** in micro-USD: `cost = tokens * price_per_mtok // 1_000_000`.
- **Every tenant-scoped row has `tenant_id NOT NULL`.**
- **No prompts or completions are stored.** Only metadata (tokens, cost, status, latency).
- Primary keys: `UUID` for entities referenced across systems, `BIGINT` identity for
  high-volume append-only rows.
- All timestamps are `TIMESTAMPTZ`, UTC.

## 2. Entity Relationship Diagram

```mermaid
erDiagram
    tenants ||--o{ api_keys : owns
    tenants ||--o{ budgets : has
    tenants ||--o{ tenant_model_permissions : granted
    tenants ||--o{ request_logs : makes
    tenants ||--o{ usage_records : incurs
    budgets ||--o{ budget_reservations : holds
    providers ||--o{ models : offers
    model_aliases ||--o{ routing_policies : "routes via"
    models ||--o{ routing_policies : target
    model_aliases ||--o{ tenant_model_permissions : "permitted"
    request_logs ||--o{ usage_records : "attempts"
    models ||--o{ usage_records : used
    budget_reservations |o--o| request_logs : "for"
    tenants ||--o{ audit_logs : "subject of"
```

## 3. Tables

Legend: **PK** primary key, **FK** foreign key, **UQ** unique, **IX** index, **NN** not null.

### 3.1 `tenants` [built, extend]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | UUID | PK | |
| name | VARCHAR(200) | NN, UQ | |
| rpm_limit | INT | NN, CHECK ≥ 0 | 0 = unlimited (built) |
| tpm_limit | INT | NN, CHECK ≥ 0, default 0 | planned |
| max_concurrency | INT | NN, CHECK ≥ 0, default 0 | planned |
| is_active | BOOLEAN | NN | built |
| created_at / updated_at | TIMESTAMPTZ | NN | `updated_at` planned |

### 3.2 `api_keys` [built, extend]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | UUID | PK | |
| tenant_id | UUID | FK → tenants, NN, IX | |
| key_hash | CHAR(64) | NN, UQ | SHA-256 hex of the raw key |
| prefix | VARCHAR(16) | NN | First 10 chars, for display |
| name | VARCHAR(200) | | |
| expires_at | TIMESTAMPTZ | | planned |
| revoked_at | TIMESTAMPTZ | | NULL = active |
| last_used_at | TIMESTAMPTZ | | planned; updated at most once/minute from Redis to avoid a write per request |
| created_at | TIMESTAMPTZ | NN | |

### 3.3 `providers` [planned, Phase 6]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | SMALLINT identity | PK | |
| name | VARCHAR(50) | NN, UQ | `openai`, `gemini` |
| adapter | VARCHAR(50) | NN | Which adapter class to use |
| base_url | TEXT | NN | |
| credential_ref | VARCHAR(100) | NN | **Name** of the env var / secret, e.g. `MC_OPENAI_API_KEY`. The secret itself is never in the DB |
| is_enabled | BOOLEAN | NN | |

### 3.4 `models` [planned, Phase 6]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | INT identity | PK | |
| provider_id | SMALLINT | FK → providers, NN | |
| upstream_name | VARCHAR(200) | NN | ID sent to the provider |
| input_price_per_mtok | BIGINT | NN, CHECK ≥ 0 | micro-USD per 1M input tokens |
| output_price_per_mtok | BIGINT | NN, CHECK ≥ 0 | micro-USD per 1M output tokens |
| context_window | INT | NN | |
| max_output_tokens | INT | NN | Used to cap `max_tokens` for reservations |
| is_enabled | BOOLEAN | NN | |
| | | UQ (provider_id, upstream_name) | |

Price changes: update the row and write an `audit_logs` entry; `usage_records` stores the cost
computed at request time, so history is unaffected.

### 3.5 `model_aliases` [planned, Phase 6]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | INT identity | PK | |
| alias | VARCHAR(200) | NN, UQ | What clients send as `model` |
| description | TEXT | | |
| is_public | BOOLEAN | NN, default false | true = every tenant may use it without a permission row |

### 3.6 `routing_policies` [planned, Phase 6/8]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | INT identity | PK | |
| alias_id | INT | FK → model_aliases, NN | |
| model_id | INT | FK → models, NN | |
| priority | SMALLINT | NN | 0 = primary, 1 = first fallback, … |
| is_enabled | BOOLEAN | NN | |
| | | UQ (alias_id, priority), UQ (alias_id, model_id) | |

### 3.7 `tenant_model_permissions` [planned, Phase 6]

| Column | Type | Constraints |
|---|---|---|
| tenant_id | UUID | FK → tenants, PK part |
| alias_id | INT | FK → model_aliases, PK part |
| created_at | TIMESTAMPTZ | NN |

### 3.8 `budgets` [built, Phase 7]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | UUID | PK | |
| tenant_id | UUID | FK → tenants, NN | |
| period_start | DATE | NN | First day of the month (UTC) |
| limit_micros | BIGINT | NN, CHECK ≥ 0 | |
| spent_micros | BIGINT | NN, default 0, CHECK ≥ 0 | Settled spend |
| reserved_micros | BIGINT | NN, default 0, CHECK ≥ 0 | Sum of active reservations |
| | | UQ (tenant_id, period_start) | |
| | | CHECK (spent_micros + reserved_micros ≤ limit_micros) **not** enforced as a constraint | Settlement may overshoot slightly when actual > estimate (see §5); enforced on reserve instead |

### 3.9 `budget_reservations` [built, Phase 7]

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | UUID | PK | |
| budget_id | UUID | FK → budgets, NN | |
| tenant_id | UUID | NN | Denormalized for isolation checks |
| request_id | VARCHAR(128) | NN, UQ | One reservation per gateway request |
| estimated_micros | BIGINT | NN, CHECK > 0 | |
| actual_micros | BIGINT | | Set on settle |
| status | VARCHAR(16) | NN, CHECK in (`active`,`settled`,`released`,`expired`) | |
| expires_at | TIMESTAMPTZ | NN | created_at + total deadline + margin |
| created_at / settled_at | TIMESTAMPTZ | | |
| | | IX (expires_at) WHERE status = 'active' | Partial index for the sweeper |

### 3.10 `request_logs` [planned, Phase 7]

One row per gateway request, including rejected ones (auth failures have `tenant_id NULL`).

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGINT identity | PK | |
| request_id | VARCHAR(128) | NN, UQ | |
| tenant_id | UUID | FK → tenants, nullable, IX | |
| api_key_id | UUID | nullable | |
| alias | VARCHAR(200) | | |
| stream | BOOLEAN | NN | |
| status_code | INT | NN | |
| error_code | VARCHAR(100) | | |
| attempts | SMALLINT | NN | Provider attempts made |
| latency_ms | INT | NN | |
| created_at | TIMESTAMPTZ | NN, IX | Later: monthly partitions |

### 3.11 `usage_records` [built, extend]

One row per **provider attempt** (fallback → several rows per request).

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGINT identity | PK | built |
| request_id | VARCHAR(128) | NN, IX | built; planned FK → request_logs.request_id |
| attempt | SMALLINT | NN | planned |
| tenant_id | UUID | NN, IX | built; planned FK → tenants |
| api_key_id | UUID | NN | built |
| model / provider / upstream_model | VARCHAR | NN | built |
| model_id | INT | FK → models | planned |
| stream | BOOLEAN | NN | built |
| status_code / error_type | INT / VARCHAR | | built |
| outcome | VARCHAR(16) | NN, CHECK in (`success`,`definite_failure`,`uncertain`) | planned (8) |
| prompt_tokens / completion_tokens / total_tokens | INT | NN | built |
| cost_micros | BIGINT | NN, default 0 | built (7, migration 0002) |
| cost_is_estimate | BOOLEAN | NN | planned: true when provider gave no usage |
| latency_ms | INT | NN | built |
| created_at | TIMESTAMPTZ | NN, IX | built; IX (tenant_id, created_at) planned for usage queries |

### 3.12 `audit_logs` [planned, Phase 5]

Control-plane changes only (keys created/revoked, limits, prices, permissions).

| Column | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGINT identity | PK | |
| actor | VARCHAR(200) | NN | `script:create_api_key`, later admin user |
| action | VARCHAR(100) | NN | `api_key.revoke`, `budget.update`, … |
| tenant_id | UUID | nullable, IX | |
| target_type / target_id | VARCHAR | NN | |
| details | JSONB | | Before/after values. **Never** secrets or key hashes |
| created_at | TIMESTAMPTZ | NN, IX | |

## 4. Tenant isolation

1. **Tenant identity comes only from the API key.** No header or body field can select a tenant.
2. Every tenant-scoped query takes `tenant_id` from `AuthContext` and filters on it. Repository
   functions require `tenant_id` as a parameter, so it can't be forgotten.
3. Redis keys are prefixed with the tenant ID (`mc:rl:{tenant}:…`).
4. Tests: for every tenant-scoped read, a test that tenant A cannot see tenant B's rows.
5. Later option: PostgreSQL Row-Level Security as defence in depth (postponed; adds complexity
   with connection pooling).

## 5. Concurrent budget reservations: no overspending

**Problem.** Tenant has $10 left. 50 requests arrive at once, each estimated at $1. A naive
"read balance → check → write" lets all 50 read "$10 left" and all pass.

**Solution: one conditional `UPDATE`.** PostgreSQL locks the budget row during the update, so
concurrent reservations run one after another *for that row*, and each sees the previous one's
result:

```sql
-- inside one transaction
UPDATE budgets
SET reserved_micros = reserved_micros + :est
WHERE tenant_id = :tenant AND period_start = :period
  AND spent_micros + reserved_micros + :est <= limit_micros
RETURNING id;
-- 0 rows → 402 budget_exceeded
INSERT INTO budget_reservations (id, budget_id, tenant_id, request_id, estimated_micros, status, expires_at)
VALUES (…, 'active', now() + interval '6 minutes');
COMMIT;
```

With $10 left, exactly 10 of the 50 succeed; 40 get 402. No `SELECT … FOR UPDATE` round-trip,
no application lock.

**Estimate must be an upper bound:**
`est = ceil(prompt_tokens_est * 1.2) * input_price + max_tokens * output_price`, where
`max_tokens` is the client's value capped at `models.max_output_tokens` (and injected if absent).
`prompt_tokens_est` uses a conservative chars/3 heuristic (no tokenizer dependency).

**Settle (idempotent):**

```sql
UPDATE budget_reservations SET status='settled', actual_micros=:actual, settled_at=now()
WHERE id=:rid AND status IN ('active','expired') RETURNING status_before;  -- via CTE
-- if it was 'active':  reserved -= est, spent += actual
-- if it was 'expired': spent += actual   (reserved was already returned by the sweeper)
```

**Expiry sweeper** (every 30 s): `active` reservations past `expires_at` → `expired`, and their
`estimated_micros` is subtracted from `reserved_micros`. This handles crashed replicas.

**Residual risk (documented, bounded):** actual cost can exceed the estimate only when the prompt
estimate is too low; the overshoot per request is small and is caught on the next reservation.
Exactly-zero overspend would require exact tokenization, which we don't claim.

**Failure mode:** if Postgres can't be reached for `reserve`, the request is rejected with
`503 policy_unavailable` (fail closed).

**At scale:** a single hot tenant puts all reservations on one row. Mitigations, in order: keep the
transaction tiny (above); then move reservations to an atomic Redis Lua script with periodic
Postgres sync, accepting a bounded overspend window. Measure first (Phase 10).

## 6. Transaction boundaries

| Operation | Transaction | Notes |
|---|---|---|
| Create tenant + first key (+ audit) | One | Built (without audit) |
| Revoke key (+ audit) | One, then Redis cache delete | Cache delete after commit |
| Budget reserve | One (UPDATE + INSERT) | Before calling the provider |
| Provider call | **No DB transaction open** | Never hold a connection during a multi-second LLM call |
| Settle + usage_records + request_logs | One | After the response finishes |
| Sweeper | One per batch | `FOR UPDATE SKIP LOCKED` so replicas don't collide |

## 7. Migration strategy (Alembic)

- One revision per change, numbered `0002_…`, `0003_…`. Never edit a revision that has been applied.
- Every migration has a working `downgrade()`; tested in CI with upgrade → downgrade → upgrade on
  real PostgreSQL (planned).
- Production changes follow **expand → migrate → contract**: add nullable column / new table,
  deploy code that writes both, backfill, then make NN / drop old in a later release.
- Catalogue seed data (providers, models, aliases) is loaded by a script from `config/models.yaml`,
  not hard-coded in migrations, so prices can change without a migration.
- Planned revisions: `0002` catalogue tables + tenant limits; `0003` budgets + reservations;
  `0004` request_logs + usage_records extensions; `0005` audit_logs.
