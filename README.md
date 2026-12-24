# IronCore — Gym Operating System

Members, memberships, billing retries, QR and fingerprint check-in, live floor
occupancy, workouts and churn analytics. The infrastructure under it is built
from scratch, in the spirit of
[build-your-own-x](https://github.com/codecrafters-io/build-your-own-x):

- **No Redis, Kafka, Celery, Elasticsearch or ORM.** The key-value store, the
  event broker, the search engine, the analytics and the biometric gate are
  written in Python and import **only the standard library** (checked by an
  import audit; their tests run on a bare Python with no packages beyond pytest).
- **No QR library.** The frontend draws check-in codes with its own
  TypeScript QR encoder (Reed–Solomon, masking, format/version bits).
- **Thin glue.** FastAPI only parses HTTP and checks access; SQLite (plain
  `sqlite3`) holds the relational data; the UI is Next.js + Tailwind +
  `lucide-react`, with no component kit.

## Live

| | |
|---|---|
| **Live demo** | https://ironcore-gym-os-rho.vercel.app — sign in as `owner / ironcore-owner`, `trainer / ironcore-trainer` or `member / ironcore-member` (one-click buttons on the login page) |
| **API (Render)** | https://ironcore-gym-os.onrender.com (docs at [`/docs`](https://ironcore-gym-os.onrender.com/docs)). The frontend reaches it through its own `/api` proxy, so the login cookie stays same-origin |
| **GitHub** | https://github.com/antarikshmundle/ironcore-gym-os |

> The API runs on Render's free tier, which sleeps when idle: the first
> request can take about 30–50 seconds while it wakes up. If sign-in says it
> cannot reach the API, wait a moment and try again.

## Architecture

```
                      ┌──────────────────────────────────────────┐
                      │  engine/kv_server.py   (optional daemon) │
                      │  RESP2 over TCP :6380 · TTLs · WAL       │
                      │  MULTI/EXEC/WATCH                        │
                      └────────────────────▲─────────────────────┘
                                           │ RESP2 · pooled connections
                                           │ (engine/kv_client.py)
                                           │ IRONCORE_KV_URL=kv://host:6380
                                           │ unset → the same KVStore runs embedded
┌──────────────────────────────────────────┴───────────────────────────────────┐
│  api/main.py  — FastAPI, one process                                         │
│                                                                              │
│   routes ──► api/services.py ──┬──► db/database.py      SQLite (WAL mode)    │
│                                │     members, memberships, invoices,         │
│                                │     check-ins, workouts, devices, audit     │
│                                ├──► engine/event_broker.py  (embedded)       │
│                                │     topic logs on disk, consumer groups,    │
│                                │     retries + backoff, dead-letter queues   │
│                                ├──► engine/search_engine.py  BM25, in memory │
│                                ├──► engine/analytics.py      churn, heatmap  │
│                                └──► engine/biometric.py      gate, heartbeats│
│                                                                              │
│   api/live.py  tails the broker's topic logs ──► GET /events/stream (SSE)    │
└──────────────────────────────────────────▲───────────────────────────────────┘
                                           │ HTTP (JSON) + Server-Sent Events
                                           │ HttpOnly SameSite=Lax session cookie
                                           │ + X-IronCore-CSRF header on writes
┌──────────────────────────────────────────┴──────┐  ┌──────────────────────────┐
│  frontend/  Next.js · Tailwind · lucide-react   │  │  fingerprint terminals   │
│  src/lib/sse.ts  SSE parser + reconnect/resume  │  │  POST /devices/heartbeat │
│  src/lib/qr.ts   QR encoder                     │  │  POST /checkin/biometric │
└─────────────────────────────────────────────────┘  │  device id + secret      │
                                                     └──────────────────────────┘
```

A check-in, end to end: the kiosk scan (or fingerprint tap) is authorised,
written to SQLite, counted in the KV store (presence key + occupancy
counter, one atomic transaction), then published as `member.checked_in`. Broker
consumers send notifications and write the audit trail; the live hub tails the
same topic log and pushes the check-in and the new occupancy to every open
dashboard.

## Core engines

| Engine | Problem it solves |
|---|---|
| `backend/engine/kv_server.py` + `kv_client.py` | Fast, expiring state shared by API processes: sessions, single-use QR tokens, occupancy, rate limits, device heartbeats. A Redis-style store with lazy + min-heap active TTL expiry, a CRC-checked write-ahead log with compaction, the RESP2 protocol over TCP, and MULTI/EXEC with WATCH. The client is a thread-safe connection pool with pipelining and `transact()` (optimistic locking with retry). |
| `backend/engine/event_broker.py` | Side effects that may fail or must not block a request: notifications, payment retries, the audit trail. Kafka-style append-only topic logs, consumer groups with committed offsets, at-least-once delivery, exponential backoff whose attempt count and due time are persisted (a restart resumes the schedule), dead-letter queues. |
| `backend/engine/search_engine.py` | Ctrl+K search across members, workouts and the audit log. Tokenizer with accent folding and a conservative plural stemmer, an inverted index with incremental updates, BM25 ranking with field weights, prefix matching for search-as-you-type. |
| `backend/engine/analytics.py` | Which members are about to leave, and when the floor is busy: a 0–100 churn risk score with plain-English reasons, and a weekday × hour occupancy heatmap. |
| `backend/engine/biometric.py` | Turnstile decisions from fingerprint readers. Device secrets stored as SHA-256 and compared in constant time; template identifiers hashed again before storage (never images); denials for unknown fingers and frozen, expired or missing memberships; double-tap dedupe with a KV `SET NX PX` window; online/offline from heartbeat keys that expire on their own. |
| `backend/api/auth.py` | Logins and sessions without an auth library: scrypt password hashes, HMAC-signed session tokens kept in the KV store (logout takes effect at once), owner / trainer / member roles. Delivered as an HttpOnly cookie with a CSRF header check. |
| `frontend/src/lib/qr.ts` | Rotating check-in QR codes drawn in the browser without a library: byte-mode encoding, Reed–Solomon error correction over GF(256), all 8 masks with penalty scoring, versions 1–10. |

Also from scratch: `backend/api/live.py` (the SSE hub: role-filtered events,
`Last-Event-ID` resume, slow-client cut-off) and `frontend/src/lib/sse.ts` (a
spec-following SSE parser over `fetch`, so the stream can send cookies and
custom headers).

## Verified numbers

| What | Result | How |
|---|---|---|
| Backend tests | **358 passing** | `python -m pytest`; API tests run twice, against the embedded KV store and against the TCP daemon |
| Stdlib-only engines | **210 passed, 21 skipped** on a bare Python without FastAPI | engine tests only; the skipped ones need the API. An AST import audit finds no non-stdlib imports in `engine/` |
| QR encoder | **160 / 160 symbols identical** to Python's `qrcode` package | versions 1–10, EC levels L and M, all 8 masks, matrices from `npm run test:qr -- --dump` (the comparison script is not in the repo) |
| Scan → dashboard | **31 ms** and **141 ms** in two local runs | from the scan request to the check-in arriving on an open SSE stream, including the QR issue and scan HTTP requests |
| `/search` round trip | **7.8 ms** and **11.7 ms** in two local runs | of that, BM25 ranking took 0.37–0.81 ms (`took_ms` in each response) |
| Biometric check-in, live | **16 / 16 checks** against a running server | heartbeat and CORS, wrong secret → 401, granted / double tap / frozen / unknown, SSE event with `method=biometric`, scan counters, offline detection after heartbeats stop |
| Retry durability | a billing retry **resumed as attempt 3 at its persisted due time** after the API was killed mid-backoff | read back from the broker's offsets WAL; also covered by the broker tests |

Timings are from a single Windows development machine, measured once or
twice; they are indications, not benchmarks.

## Quick start

Requirements: Python 3.10+ and Node 20+. The backend serves on
http://localhost:8000 (API docs at `/docs`), the frontend on
http://localhost:3000.

### Install

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate            # Windows      (macOS / Linux: source .venv/bin/activate)
pip install fastapi uvicorn httpx pytest

cd ../frontend
npm install
```

### Option A: embedded mode (2 terminals)

The KV store runs inside the API process.

```powershell
# terminal 1 — backend (PowerShell)
cd backend
$env:IRONCORE_DEMO_MODE="1"; $env:IRONCORE_BILLING_RETRY_BASE="3"
python -m uvicorn api.main:app --port 8000 --timeout-graceful-shutdown 3
```

```bash
# terminal 1 — backend (Bash)
cd backend
IRONCORE_DEMO_MODE=1 IRONCORE_BILLING_RETRY_BASE=3 \
  python -m uvicorn api.main:app --port 8000 --timeout-graceful-shutdown 3
```

```bash
# terminal 2 — frontend
cd frontend
npm run dev                      # or: npm run build && npm start
```

### Option B: standalone KV daemon (3 terminals)

Sessions, QR tokens, occupancy and rate limits then live in their own process
and survive API restarts. `redis-cli -p 6380` works against it too.

```bash
# terminal 1 — KV daemon
cd backend
python -m engine.kv_server serve --port 6380 --wal data/kv.wal
```

```powershell
# terminal 2 — API (PowerShell)
cd backend
$env:IRONCORE_KV_URL="kv://127.0.0.1:6380"; $env:IRONCORE_DEMO_MODE="1"; $env:IRONCORE_BILLING_RETRY_BASE="3"
python -m uvicorn api.main:app --port 8000 --timeout-graceful-shutdown 3
```

```bash
# terminal 2 — API (Bash)
cd backend
IRONCORE_KV_URL=kv://127.0.0.1:6380 IRONCORE_DEMO_MODE=1 IRONCORE_BILLING_RETRY_BASE=3 \
  python -m uvicorn api.main:app --port 8000 --timeout-graceful-shutdown 3
```

```bash
# terminal 3 — frontend
cd frontend
npm run dev
```

Optional: `python -m engine.kv_server cli -p 6380` opens our own CLI against the daemon.

The flags used above:

- `IRONCORE_DEMO_MODE=1` turns on the payment simulator (`/dev/gateway/{id}`).
  Without it, that route returns 404.
- `IRONCORE_BILLING_RETRY_BASE=3` sets the first billing retry to 3 s instead
  of 30 s, so you can watch the backoff live.
- `IRONCORE_KV_URL` points the API at the daemon.
- `--timeout-graceful-shutdown 3` lets Ctrl+C close open live-event streams.
  Without it, uvicorn waits for every browser tab to disconnect.

Open **http://localhost:3000**, not `127.0.0.1`. The session is a
`SameSite=Lax` cookie, and `localhost` and `127.0.0.1` are different sites to a
browser. By default the frontend calls the API on its own host name at port
8000.

On first start the backend creates `backend/data/` and seeds demo data: 22
members, 90 days of check-ins, plans, workouts, three registered devices and
three enrolled fingers. To start over, stop the server and delete
`backend/data/`.

### Demo accounts (local development only)

| Role | Username | Password | Can |
|---|---|---|---|
| Owner | `owner` | `ironcore-owner` | everything, including logins and devices |
| Trainer | `trainer` | `ironcore-trainer` | kiosk, members & billing, analytics, system |
| Member | `member` | `ironcore-member` | own QR pass, own workouts & notifications |

The login page has one-click buttons for each. Seeding only runs on an empty
database and only with `IRONCORE_SEED_DEMO=1` (the default).

### Tests

```bash
cd backend
python -m pytest                      # 358 tests

# The engines on their own: no FastAPI needed
python -m pytest tests/test_kv_server.py tests/test_kv_client.py tests/test_event_broker.py \
  tests/test_analytics.py tests/test_search_engine.py tests/test_biometric.py

cd ../frontend
npm run typecheck                     # tsc, plus a stricter pass over src/
npm run test:qr                       # QR encoder self-test (160 symbols)
npm run test:sse                      # SSE parser fed one character at a time
```

## Things to try

1. **QR replay protection:** sign in as trainer → *Check-in* → pick a member →
   *Send current code to kiosk* → *Scan* (admitted, occupancy goes up) →
   *Replay last code* (rejected with 410: the token was consumed with `GETDEL`).
2. **Biometric terminal:** sign in as owner → *Check-in* → *Biometric terminal*
   → *Register terminal*. Tap the sensor with *Demo Member · Right Thumb*:
   ACCESS GRANTED, a 3 s gate bar and a live occupancy change. Tap again at
   once: the double tap is ignored. *Tara Fernandes* (frozen) and *Unknown
   finger* are denied. Close the tab and *System → Connected hardware* shows the
   terminal go offline about 30 s later.
3. **Billing retries and the DLQ:** *Members* → a member with an unpaid invoice
   → *Simulate failure* → *Recovers on retry*, then *Bank down*. Every retry
   streams in with its backoff delay; the dead letter appears on *System*.
4. **Search:** Ctrl+K (⌘K) anywhere. "dead" finds deadlifts; "payment failed"
   finds audit entries. Members only find their own profile and workouts.
5. **System internals:** consumer-group lag, KV keys by prefix, WAL size and the
   audit trail, pushed over SSE. *Run daily jobs* is idempotent: run it twice
   and nothing is sent twice.

## API surface

Interactive docs at http://localhost:8000/docs. Access levels:

| Level | Examples |
|---|---|
| public | `GET /health`, `POST /auth/login` |
| device (device id + secret, no session) | `POST /devices/heartbeat`, `POST /checkin/biometric` |
| any signed-in user | live occupancy, plans, own profile, `GET /events/stream`, `GET /search` |
| staff (owner, trainer) | members, memberships, `POST /checkin/scan`, analytics, enrollments, `/admin/*` |
| owner | `POST /auth/users`, `POST /devices/register`, enabling/disabling devices |

Scripts can use `Authorization: Bearer <token>` (the token is also in the
login response). Cookie-authenticated requests must send `X-IronCore-CSRF: 1`
on anything but GET.

## Deployment

The frontend runs on Vercel, the backend on Render. The browser only talks to
the Vercel origin: `next.config.ts` proxies `/api/*` to the backend
(`IRONCORE_API_ORIGIN`). The session cookie is therefore first-party and keeps
`SameSite=Lax`, which also works in browsers that block third-party cookies.

- Vercel: leave `NEXT_PUBLIC_API_URL` unset (or set it to `/api`).
- Render: set `IRONCORE_COOKIE_SECURE=1`, `IRONCORE_SECRET_KEY`, and
  `IRONCORE_SEED_DEMO` as appropriate. CORS already allows the Vercel origin
  for direct calls; `IRONCORE_CORS_ORIGINS` replaces that list.

## Production notes and trade-offs

- **One API process.** The event broker is embedded in the API and owns its
  topic logs on disk, so run a single uvicorn process (no `--workers N`). The KV
  store can already be shared over TCP; the broker cannot yet.
- **In-memory search index.** It is rebuilt from SQLite at startup and then
  kept up to date incrementally. Fine for one gym's data; startup time grows
  with the number of rows, and the index uses memory in the API process.
- **Single-node storage.** SQLite in WAL mode and the KV store's WAL give
  crash recovery on one machine. There is no replication.
- **HTTPS.** Set `IRONCORE_COOKIE_SECURE=1` so the session cookie is only sent
  over HTTPS, and list the real frontend origin in `IRONCORE_CORS_ORIGINS`.
- **Secrets and demo data.** Set `IRONCORE_SECRET_KEY` and
  `IRONCORE_SEED_DEMO=0` anywhere real; leave `IRONCORE_DEMO_MODE` unset.
- **Biometric hardware.** The reader protocol (heartbeat + scan with a device
  secret) is implemented and tested, and a browser simulator drives it; no
  physical reader has been connected. The simulator keeps its device secret
  in `localStorage`, which is acceptable for a demo only.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `IRONCORE_DATA_DIR` | `data` | SQLite DB, KV WAL, broker logs, signing key |
| `IRONCORE_SECRET_KEY` | generated into `data/secret.key` | HMAC key for session tokens |
| `IRONCORE_SEED_DEMO` | `1` | Seed demo data and logins into an empty database |
| `IRONCORE_DEMO_MODE` | `0` | `1` enables `/dev/gateway/{id}` (payment simulator); otherwise it is a 404 |
| `IRONCORE_KV_URL` | *(unset: embedded)* | `kv://host:port` of an external `kv_server` daemon |
| `IRONCORE_BILLING_RETRY_BASE` | `30` | First billing retry delay in seconds (doubles each time) |
| `IRONCORE_COOKIE_SECURE` | `0` | `1` marks the session cookie `Secure` (set it behind HTTPS) |
| `IRONCORE_CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000,https://ironcore-gym-os-rho.vercel.app` | Allowed frontend origins, comma-separated (replaces the default list) |
| `IRONCORE_SESSION_TTL` | `43200` | Session lifetime in seconds |
| `IRONCORE_RATE_LIMIT` | `300` | Requests per minute per client IP |
| `IRONCORE_QR_TTL` | `30` | Seconds a check-in QR code stays valid |
| `IRONCORE_DEVICE_HEARTBEAT_TTL` | `30` | Seconds without a heartbeat before a device counts as offline |
| `IRONCORE_GATE_OPEN_MS` | `3000` | How long the gate opens on a granted biometric scan |
| `NEXT_PUBLIC_API_URL` | local: page host, port 8000; deployed: `/api` | API base URL for the frontend (`frontend/.env.local`). Leave unset on Vercel |
| `IRONCORE_API_ORIGIN` | `https://ironcore-gym-os.onrender.com` | Frontend build setting: where `/api/*` is proxied (`next.config.ts`) |

## Repository layout

```
backend/
  engine/     kv_server, kv_client, event_broker, search_engine, analytics, biometric  (stdlib only)
  db/         database.py: schema migrations + queries (sqlite3)
  api/        FastAPI app, services, auth, live events, search index, hardware, demo seed
  tests/      pytest suites
frontend/
  src/app/    pages: dashboard, members, check-in, workouts, system, login
  src/lib/    api client, auth, live events (sse.ts), QR encoder (qr.ts)
  scripts/    QR and SSE self-tests, icon generator
```
