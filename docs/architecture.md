# Architecture

mini-ledger has two local interfaces, an HTTP API and an MCP server, in front
of one PostgreSQL database. They share application services; every write is one
transaction, every read is one query, and the guarantees the system cares about
live as close to the data as possible.

This document describes the moving parts, how they connect, and which layer is
responsible for which rule. It describes the code as it exists today, not as it
might be extended. The MCP server is a second adapter over the same application
services, not an HTTP proxy and not a second owner of ledger rules.

## Reading order for reviewers

If you are skimming the code rather than running it:

1. `app/main.py` — app factory and HTTP routers
2. `app/routers/entries.py` — HTTP edge for the interesting operation
3. `app/services/ledger.py` — invariants, locking, idempotency, balance query
4. `app/models.py` + `alembic/versions/` — schema and database-side guarantees
5. `mcp_server/server.py` — MCP tools, resources, and prompt adapter
6. `tests/` — the claims above, exercised against real Postgres

## System context

```mermaid
flowchart LR
    client["HTTP client<br/>curl, service, tests"] -->|"JSON over HTTP :8000"| api["mini-ledger API<br/>FastAPI + uvicorn"]
  host["MCP host<br/>Inspector, VS Code"] -->|"stdio JSON-RPC"| mcp["mini-ledger MCP<br/>server"]
    api -->|"SQLAlchemy 2.0 + psycopg 3<br/>one session per request"| db[("PostgreSQL 16<br/>:5433 on the host")]
  mcp -->|"SQLAlchemy 2.0 + psycopg 3<br/>one session per tool/resource"| db
    ops["Operator"] -->|"alembic upgrade head"| db
    ci["GitHub Actions"] -->|"ruff, mypy, pytest"| api
    ci -->|"postgres service container"| db
```

There is no message broker, no cache, and no second datastore. Both adapters
use the same Postgres database and Alembic schema.

## Components

```mermaid
flowchart TB
    subgraph edge["Edge"]
        main["main.py<br/>create_app, /healthz, /readyz"]
        obs["observability.py<br/>request id + JSON request log"]
        accounts_router["routers/accounts.py<br/>create / list / get / balance"]
        entries_router["routers/entries.py<br/>post entry (201/200/409/422), list, get entry"]
        reports_router["routers/reports.py<br/>GET /trial-balance"]
        mcp_server["mcp_server/server.py<br/>tools, resources, prompt"]
    end

    subgraph contract["Contract"]
        schemas["schemas.py<br/>Pydantic v2 request + response models"]
    end

    subgraph domain["Domain"]
        ledger["services/ledger.py<br/>post_entry, account_balance<br/>list_entries, trial_balance<br/>LedgerError hierarchy"]
    end

    subgraph persistence["Persistence"]
        models["models.py<br/>Account, JournalEntry, JournalLine<br/>DB constraints"]
        db["db.py<br/>engine, SessionLocal, get_session"]
        config["config.py<br/>Settings (LEDGER_*)"]
    end

    migrations["alembic/versions/<br/>0001 schema + triggers<br/>0002 idempotency index<br/>0003 balance trigger, 0004 pagination index"]

    main --> accounts_router
    main --> entries_router
    main --> reports_router
    main --> obs
    accounts_router --> schemas
    entries_router --> schemas
    reports_router --> schemas
    accounts_router --> ledger
    entries_router --> ledger
    reports_router --> ledger
    mcp_server --> ledger
    accounts_router --> models
    entries_router --> models
    mcp_server --> models
    ledger --> models
    db --> config
    accounts_router --> db
    entries_router --> db
    reports_router --> db
    mcp_server --> db
    migrations --> models
```

### Layer responsibilities

| Layer | Owns | Does not own |
|---|---|---|
| `routers/` | HTTP shape, status codes, headers, translating `LedgerError` into responses | business rules |
| `mcp_server/` | MCP tools/resources/prompts, MCP input/output and error translation | ledger rules, authentication, persistence policy |
| `schemas.py` | payload validation and response serialisation | database access |
| `services/ledger.py` | invariants, transaction flow, lock ordering, idempotency, balance arithmetic | anything FastAPI-specific |
| `models.py` | table shape, constraints, relationships | queries beyond mapping |
| `alembic/` | schema evolution, append-only triggers, partial index | application logic |
| `config.py` | env-driven settings, one entry point for the database URL | — |

The rule the layout enforces: either adapter may read a model directly for a
trivial lookup (fetch an account by id, fetch an entry), but nothing that has a
domain rule attached to it happens outside `services/ledger.py`. Posting,
balance arithmetic, and entry pagination are shared service operations.

## Data model

```mermaid
erDiagram
    ACCOUNTS ||--o{ JOURNAL_LINES : "posted to"
    JOURNAL_ENTRIES ||--|{ JOURNAL_LINES : "contains (2+ lines)"
    ACCOUNTS {
        uuid id PK
        varchar_32 code UK "unique account code, e.g. 1000"
        varchar_120 name
        varchar_16 type "asset | liability | equity | income | expense"
    }
    JOURNAL_ENTRIES {
        uuid id PK
        timestamptz created_at "DEFAULT now(), index (created_at, id)"
        varchar_255 description "nullable"
        varchar_255 idempotency_key "nullable, partial unique index"
        varchar_64 request_fingerprint "nullable, sha256 of payload"
    }
    JOURNAL_LINES {
        uuid entry_id PK,FK
        int position PK
        uuid account_id FK "indexed"
        varchar_8 side "debit | credit"
        bigint amount "CHECK amount > 0"
    }
```

Database-side guarantees (all in migrations, not just in Python):

- `journal_lines.amount > 0`, `side` and `accounts.type` limited to their
  allowed values by CHECK constraints.
- `journal_lines` has a composite primary key `(entry_id, position)`, so a line
  has no independent identity to mutate.
- `journal_entries` and `journal_lines` reject `UPDATE` and `DELETE` through the
  `reject_ledger_mutation()` trigger (migration 0001).
- `journal_entries.idempotency_key` is unique where not null, through a partial
  index (migration 0002).
- Foreign keys tie lines to entries and accounts; an entry's lines can never
  outlive it.
- `journal_lines` inserts are checked at `COMMIT` by a deferred constraint
  trigger: an entry must have at least two lines, and debits must equal credits
  (migration 0003).

There is no balance column anywhere. `account_balance()` computes it per
request.

## Write path: `POST /entries`

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant R as entries router
    participant S as services/ledger.py
    participant DB as PostgreSQL

    C->>R: POST /entries (optional Idempotency-Key)
    R->>R: EntryCreate validation<br/>2+ lines, positive amounts, one line per account
    R->>S: post_entry(session, payload, key)
    S->>S: sum(debits) == sum(credits)? else UnbalancedEntry
    alt Idempotency-Key supplied
        S->>DB: SELECT entry WHERE idempotency_key = key
        alt key already committed
            DB-->>S: existing entry + fingerprint
            S-->>R: PostingResult(replayed=True) or IdempotencyConflict
            R-->>C: 200 + Idempotent-Replay: true, or 409
        end
    end
    S->>DB: SELECT ... FOR UPDATE ORDER BY id
    DB-->>S: locked account rows (or a missing id)
    alt any account missing
        S-->>R: UnknownAccount
        R-->>C: 422
    end
    S->>DB: INSERT journal_entries + journal_lines, then flush
    alt concurrent request inserted the same key first
        DB-->>S: IntegrityError from the partial unique index
        S->>DB: ROLLBACK, SELECT by key
        DB-->>S: winner's entry
        S-->>R: PostingResult(replayed=True) or IdempotencyConflict
        R-->>C: 200 or 409
    else insert accepted
        S->>DB: COMMIT
        S-->>R: PostingResult(replayed=False)
        R-->>C: 201 + entry
    end
```

Three things in that diagram are the point of the project:

- **The invariant check is the first thing that happens.** An unbalanced entry
  never reaches the database and never takes a lock. The same rule is checked
  again by Postgres at `COMMIT` (the deferred constraint trigger), so a writer
  that skips the service hits the same wall.
- **Locks are acquired in id order.** Two postings touching the same accounts in
  opposite request order cannot deadlock, because the database sees the same
  lock order from both.
- **The unique index is the race resolver.** Two requests carrying one key that
  arrive at the same time both pass the initial lookup; one inserts, the other
  blocks on the index, gets an integrity error and turns into a replay or a
  conflict. No in-process dedupe, no second datastore.

## Read path: `GET /accounts/{id}/balance`

```mermaid
sequenceDiagram
    participant C as Client
    participant A as accounts router
    participant DB as PostgreSQL

    C->>A: GET /accounts/{id}/balance?as_of=YYYY-MM-DD
    A->>DB: SELECT account WHERE id = ...
    alt unknown account
        A-->>C: 404
    end
    A->>DB: single aggregate query<br/>SUM(amount) FILTER (side='debit'), SUM(amount) FILTER (side='credit')<br/>JOIN journal_entries ON ... WHERE account_id = ...<br/>and created_at before as_of + 1 day
    DB-->>A: debit total, credit total
    A-->>C: balance signed toward the account's normal side
```

The balance is one SQL statement over `journal_lines` joined to
`journal_entries`, which gives it a single consistent snapshot under Postgres'
default READ COMMITTED isolation. The `as_of` cutoff is the midnight UTC
boundary of the following day, so a date includes that whole UTC day.

### Listing entries

`GET /entries` is keyset pagination rather than `OFFSET`. Rows are ordered by
`(created_at DESC, id DESC)`; the cursor is the base64 JSON of the last row's
`(created_at, id)`; the next page asks for `(created_at, id) <` that pair with
`LIMIT limit + 1`, where the extra row only answers "is there another page".
Because the predicate is anchored to a row value instead of a count of skipped
rows, an entry inserted between two page requests cannot make a page repeat or
skip one. The tie-break on `id` is what lets entries with identical timestamps
page cleanly, and `ix_journal_entries_created_at_id` serves both the ordering
and the comparison.

### Trial balance

`GET /trial-balance?as_of=` returns every account's debit and credit totals plus
the grand totals, in one statement:

```sql
SELECT a.code, a.name, a.type,
       COALESCE(SUM(l.amount) FILTER (WHERE l.side = 'debit'  AND e.created_at < :cutoff), 0),
       COALESCE(SUM(l.amount) FILTER (WHERE l.side = 'credit' AND e.created_at < :cutoff), 0)
FROM accounts a
LEFT JOIN journal_lines   l ON l.account_id = a.id
LEFT JOIN journal_entries e ON e.id = l.entry_id
GROUP BY a.id
ORDER BY a.code
```

The `as_of` cutoff and the debit/credit split live in the same aggregate's
`FILTER` clauses, so accounts with no postings stay in the report with zeros,
and the grand totals are computed from the same rows rather than a second
query. Under READ COMMITTED one statement reads one snapshot: a commit that
lands while the request runs shows up in full on the next request or not at
all, never as half of an entry.

## Enforcement matrix

| Rule | Enforced by | Where |
|---|---|---|
| amounts are positive integers | Pydantic + CHECK | `schemas.py`, `ck_journal_lines_amount_positive` |
| 2+ lines per entry | Pydantic + deferred trigger | `EntryCreate.lines`, migration 0003 |
| one line per account per entry | Pydantic | `EntryCreate._reject_duplicate_accounts` |
| debit total equals credit total | service + deferred trigger | `post_entry`, migration 0003 |
| referenced accounts exist | service + foreign key | `post_entry`, `fk_journal_lines_account_id` |
| posted entries and lines are immutable | database trigger | migration 0001 |
| one entry per idempotency key | partial unique index | migration 0002 |
| same key + different payload → 409 | service | `ledger._replay` |
| balances never stored | design | `account_balance` |
| consistent lock order | service | `ORDER BY id` in the `FOR UPDATE` select |

Two checks overlap on purpose. `post_entry` sums the lines before touching the
database so the API can answer `422` with both totals in the message; the
deferred trigger runs inside `COMMIT` and is what makes the rule true for a
writer that never calls the service — psql, an import script, a future endpoint.
Because the trigger is deferred, it sees the finished entry rather than the
first line inserted.

## Runtime topology

**Local development.** `docker compose up -d db` starts Postgres 16 on host port
5433. `uvicorn app.main:app` runs on the host and reaches the database through
`LEDGER_DATABASE_URL`, which `app/config.py` reads from the environment. The
MCP server runs separately with `python -m mcp_server` over stdio (or
`mcp dev mcp_server/server.py` when using the Inspector) and opens its own
SQLAlchemy session for each tool/resource call. This is a local trusted-process
design; neither interface currently authenticates end users.

**Tests.** `pytest` uses `LEDGER_TEST_DATABASE_URL` (default: the same server,
database `ledger_test`). `tests/conftest.py` creates that database if needed,
runs `alembic upgrade head` against it, and truncates the three tables between
tests. There is no SQLite substitute: row locks, triggers and the partial index
are what the suite is testing.

**CI.** GitHub Actions starts a `postgres:16-alpine` service container, installs
the package with dev dependencies, then runs `ruff check`,
`ruff format --check`, `mypy` (strict), a migration round-trip (`upgrade head`,
`downgrade base`, `upgrade head`) followed by `alembic check` for model drift,
and `pytest`.

## Observability

Every HTTP request gets a request id. It is taken from the incoming
`X-Request-ID` header when it looks safe (up to 128 characters of
`[A-Za-z0-9._-]`), generated otherwise, echoed on the response, and written
to one JSON line on stderr together with method, path, status and duration:

```json
{"time": "2026-12-30T11:20:16.782+00:00", "level": "INFO", "logger": "app.observability",
 "message": "request completed", "request_id": "demo-1", "method": "GET",
 "path": "/healthz", "status": 200, "duration_ms": 4.96}
```

The middleware is a plain ASGI callable rather than `BaseHTTPMiddleware`: it never
reads a body, so it does not need the response buffering the latter adds. A
request that raises before a response starts is logged with status 500 and the
exception still reaches Starlette's error handler.

Two probes answer different questions. `GET /healthz` is liveness and never
touches Postgres. `GET /readyz` runs `SELECT 1` through the ordinary session
dependency and answers `503 {"detail": "database is unreachable"}` when that
fails, so a load balancer stops sending traffic while the process is still
alive.

## Concurrency model in one paragraph

Each request gets its own SQLAlchemy session and therefore its own connection
and transaction. Isolation is Postgres' default, READ COMMITTED. Writers that
touch the same accounts serialise on `FOR UPDATE`; writers that collide on an
idempotency key serialise on the unique index. Both aggregate reads — one
account's balance and the trial balance — are a single statement each and
therefore a single snapshot. Two separate statements in one request would not
be a shared snapshot; the entries list does use two (entries, then their lines
by id), which is safe only because posted entries and lines are immutable.

## Extension points

The service layer takes a `Session` and plain data objects, and returns ORM
objects or small dataclasses. That makes it callable from any adapter that can
provide a session:

- the HTTP routers in `app/routers/` (today),
- a CLI or batch importer (not built),
- the MCP server in `mcp_server/`, exposing the same operations as tools,
  resources, and a prompt.

An adapter should reuse `app/schemas.py` for validation and `services/ledger.py`
for behaviour, and keep its own translation of `LedgerError` into whatever the
transport considers an error. The MCP adapter shares services with REST and
uses direct database reads for simple lookups; a remote or multi-user deployment
could instead make MCP call the authenticated HTTP API so identity and policy
stay at that boundary.

## Non-goals

Out of scope on purpose: authentication and authorisation, multi-currency
amounts, account hierarchies, background jobs, caching, and horizontal scale.
See the README's "Known limitations" for the consequences of each.
