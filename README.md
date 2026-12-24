# DropLink

**Drop files on one device. Pick them up on another.**

DropLink is a browser-based, temporary file-sharing application designed for transferring files between a PC and a phone without creating an account, installing an app, or joining the same Wi-Fi network.

The goal is a simple, reliable exchange: upload files, share a short code or QR code, and download them before the transfer expires.

> **Development status:** MVP in progress. The frontend prototype, database foundation, Storage helpers, cleanup lifecycle and local download architecture benchmarks are implemented. The FastAPI entry point currently exposes only `GET /healthz`. Hosted foundation verification, live transfer APIs, frontend integration and public release are pending.

## How it works

1. **Send:** Select up to 10 files on the sending device.
2. **Upload:** DropLink validates the transfer and allows the browser to upload directly to private cloud Storage.
3. **Share:** Once the upload is verified, a six-character code and QR code identify the active transfer.
4. **Receive:** Open DropLink on another device, enter the code or scan the QR code, and download the files.
5. **Expire:** The transfer becomes unavailable after two hours or when the sender cancels it. Cleanup removes the stored objects and verifies their absence.

This is the intended MVP experience; the full flow is not yet deployed.

## MVP scope

| Capability | Design |
| --- | --- |
| Account or app installation | Not required |
| Devices | Modern desktop and mobile browsers |
| Network | Internet access; devices need not share Wi-Fi |
| Transfer limit | 1–10 files, up to 50 MiB (52,428,800 bytes) per file and per transfer in the current implementation |
| Sharing | Six-character code and QR code |
| Transfer lifetime | 120 minutes from successful activation |
| Downloads | Direct from private Storage using short-lived signed URLs |
| Cancellation | Sender-only authorization; blocks new downloads and queues cleanup |
| Infrastructure | ₹0 target, subject to verified free-tier quotas |

DropLink is intentionally designed for short-lived handoffs rather than permanent cloud file libraries. It is not a peer-to-peer service, an end-to-end encrypted messenger, or a substitute for long-term backup.

## Architecture

```mermaid
flowchart LR
    S[Sender browser] -->|Create and activate transfer| API[FastAPI]
    R[Receiver browser] -->|Resolve code and authorize download| API
    API <-->|Metadata and lifecycle| DB[(PostgreSQL)]
    API -->|Request signed URLs and cleanup| ST[(Private Supabase Storage)]
    S -->|Direct file upload| ST
    ST -->|Direct file download| R
    W[Cleanup worker] --> DB
    W --> ST
```

In the V1 design, FastAPI is the **control plane**: it validates requests, manages transfer metadata, and decides when access is permitted. Supabase Storage is the **data plane**: browsers send and receive file bytes directly. PostgreSQL stores metadata, expiry, code claims and durable cleanup jobs, not the file payloads.

**Candidate A** is the V1 direction, pending hosted acceptance. **Candidate B**, which streams files through FastAPI, remains a benchmark reference. **Candidate C**, which explored custom JWT-based Storage authorization, is shelved for V1.

## Technology stack

| Layer | Technology | Role |
| --- | --- | --- |
| Frontend | React, TypeScript, Vite | Responsive sender and receiver experience |
| Backend | Python, FastAPI | Validation, authorization, transfer APIs |
| Database | Supabase PostgreSQL, psycopg | Transactional metadata and lifecycle state |
| Object Storage | Private Supabase Storage | Direct file uploads and downloads |
| Testing | Vitest, Testing Library, pytest, Ruff | Frontend and backend verification |
| Planned hosting | Render Static Site and Render Free Web Service | Frontend and API hosting |

The deployment target is a strictly ₹0 MVP. Verify the effective free-tier upload cap in development before signing off on the 50 MiB boundary. Hosting quotas and unattended cleanup during inactivity must be verified before launch.

## Repository layout

```text
DropLink/
├── README.md
├── .env.example
├── frontend/
│   ├── src/                    # React prototype and styles
│   └── package.json
└── backend/
    ├── app/
    │   ├── main.py             # API entry point and lifecycle
    │   ├── config.py           # Runtime configuration
    │   ├── database.py         # PostgreSQL connections
    │   ├── repositories.py     # Transfer and cleanup persistence
    │   ├── transfers.py        # Transfer service foundations
    │   ├── storage/            # Storage adapter and object keys
    │   └── cleanup/            # Cleanup service and worker
    ├── migrations/             # Versioned PostgreSQL migrations
    ├── benchmarks/             # Isolated architecture experiments
    ├── tests/                  # Backend tests
    └── pyproject.toml
```

## Getting started locally

Prerequisites: **Node.js 20.19+**, **Python 3.11+**, Git, and PowerShell (commands below are for Windows). Provider credentials are not required to view the frontend prototype or run default backend tests.

```powershell
git clone https://github.com/iamsaintzeno/DropLink.git
cd DropLink
```

### Frontend

From the repository root:

```powershell
cd frontend
npm ci
npm run dev
```

Open the local URL printed by Vite. The current frontend is a visual prototype, not a completed live transfer client.

### Backend

From the repository root in a separate terminal:

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Visit `http://127.0.0.1:8000/healthz`. A successful response is `{"status":"ok"}`; this checks process liveness, not database or Storage readiness. Without provider configuration the cleanup worker is disabled.

### Optional development provider setup

Copy the root `.env.example` to an ignored `.env`. Use an approved, isolated development project for hosted work. Configure the Supabase Session Pooler runtime connection, the private `droplink-files` bucket and backend-only service-role credentials. Set `FRONTEND_ORIGIN` and `VITE_API_BASE_URL` to your actual local origins.

From `backend/`, set the approved `MIGRATIONS_DATABASE_URL` (prefer direct access when reachable) or `DATABASE_URL` in the process environment, then run:

```powershell
python -m app.migration_runner up
```

The migration runner uses checksums and transactions. Rollback (`python -m app.migration_runner down`) is explicit and refuses unsafe removal of DropLink data or a nonempty managed bucket. Do not run rollback against production.

Start the configured backend from `backend/`:

```powershell
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --env-file ..\.env
```

## Verification

From `frontend/`:

```powershell
npm run lint
npm run format:check
npm test
npm run build
```

From `backend/` with its virtual environment activated:

```powershell
$env:DROPLINK_RUN_SUPABASE_INTEGRATION = '0'
$env:DROPLINK_RUN_HOSTED_BENCHMARK_TESTS = '0'
python -m ruff check .
python -m ruff format --check .
python -m pytest
python -m pytest benchmarks/download_architecture/tests
```

Default backend tests are local. Hosted tests require explicit approval, opt-in and a verified disposable development project. See the [download architecture benchmark](backend/benchmarks/download_architecture/README.md) for the separate benchmark workflow.

For the hosted foundation integration suite, set `DROPLINK_RUN_SUPABASE_INTEGRATION=1` and supply `DROPLINK_TEST_PROJECT_NAME`, `DROPLINK_TEST_PROJECT_REF`, `DROPLINK_TEST_DATABASE_URL`, `DROPLINK_TEST_SUPABASE_URL`, `DROPLINK_TEST_SERVICE_ROLE_KEY` and `DROPLINK_TEST_STORAGE_BUCKET`. Enable `DROPLINK_TEST_ALLOW_EMPTY_ROLLBACK=1` only with explicit approval on an empty development schema and bucket. Never use production credentials.

## Planned security and lifecycle

- Objects are private; only authorized, short-lived access URLs are issued.
- Transfer availability is checked server-side before metadata or new download authorization is returned.
- A previously issued signed download URL may remain usable for up to five minutes from issuance. An in-progress download may finish; saved copies cannot be recalled.
- Cleanup retries physical deletion and independently verifies object absence. The code remains reserved through final verification and a 60-minute cooldown. Unattended cleanup during hosting inactivity is a launch requirement.
- Do not commit or log database credentials, service keys, creator tokens or signed URLs.
- Never describe the service as anonymous, end-to-end encrypted or guaranteed permanently deleted.

## Roadmap

- [x] Repository scaffold and responsive frontend prototype
- [x] PostgreSQL migrations, lifecycle repositories and Storage helpers
- [x] Local download-architecture benchmarks and measurement tooling
- [ ] Phase 3 hosted foundation and Candidate A verification
- [ ] Sender upload and verified activation in the existing UI
- [ ] Receiver lookup, direct download and sender cancellation in the existing UI
- [ ] Security, quotas, unattended cleanup and cross-device verification before a controlled beta

## Development approach

Build and verify one working vertical slice at a time. Keep benchmark experiments separate from production code, preserve existing working features, report actual test results and review each milestone before moving on. Private planning and agent-guidance documents are maintained separately from the public README.
