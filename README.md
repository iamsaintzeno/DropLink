# DropLink

Temporary PC-to-phone file sharing without accounts. Select files on a PC, get a QR code and short code, then open the transfer on a phone and download the files before expiry.

> **Project status:** Phase 3 database and private-Storage foundations are
> implemented locally. Unit tests pass; migrations and provider behavior have not
> been verified against the hosted development project. Transfer endpoints,
> frontend/API integration, and deployment are not implemented.

## Product goals

- No account or app installation required for the basic flow.
- Cross-network transfer using a cloud relay, not a same-Wi-Fi-only assumption.
- Multiple-file upload and mobile-first download page.
- Short-lived transfers with server-enforced expiry and deletion.
- Distinctive, carefully engineered UI with honest progress and real states.
- Privacy-conscious defaults and verifiable behavior.

## Current status

- [x] Stack decision approved (2026-10-25)
- [x] Repository scaffold created
- [x] Local frontend starts
- [x] Local API starts
- [x] Phase 3 schema, repositories, cleanup worker, and Storage helpers implemented
- [ ] Database migrations apply
- [ ] Hosted Storage integration and signed-URL deletion behavior verified
- [ ] Create transfer works end-to-end
- [ ] Phone download works end-to-end
- [ ] Expiry and delete verified
- [ ] Deployment limits and costs reviewed
- [ ] Production deployment manually verified

Private planning and agent-guidance documents are maintained separately and are
intentionally not included in this repository.

## Stack (Approved 2026-10-25)

- **Frontend:** React + Vite + TypeScript (hosted on Render Static Site)
- **Backend:** Python + FastAPI (hosted on Render Free Web Service)
- **Database:** Supabase PostgreSQL Free (metadata)
- **File Storage:** Private Supabase Storage (browser-direct uploads via signed URLs)
- **Budget:** Strictly ₹0, no payment method required, no paid upgrades or add-ons

## Repository layout

```text
droplink/
├── README.md
├── .gitignore
├── .env.example
├── frontend/       # React + Vite + TypeScript
└── backend/
    ├── app/        # FastAPI, repositories, cleanup, Storage helpers
    ├── migrations/ # Versioned PostgreSQL SQL
    └── tests/
```

## Local development

The frontend remains a local prototype. The backend can run without provider
configuration; in that case its cleanup worker is disabled and `/healthz` remains a
process-level liveness check, not a database or Storage readiness check. Phase 3
does not add transfer endpoints or connect the frontend to the API.

### Frontend

Requires Node.js 20.19 or newer.

```powershell
cd frontend
npm ci
npm run dev
```

Run the frontend checks from `frontend/`:

```powershell
npm run lint
npm run format:check
npm test
npm run build
```

### Backend

Requires Python 3.11 or newer. From the repository root, create and activate a
virtual environment, then install the project and its development tools:

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Copy the root `.env.example` to `.env` and set backend values locally before enabling
the cleanup worker. Use the Supabase Session Pooler for runtime `DATABASE_URL`;
`SUPABASE_STORAGE_BUCKET` must be `droplink-files`. Keep the service-role key
backend-only. Apply migrations explicitly from `backend/` using
`MIGRATIONS_DATABASE_URL` (prefer a direct connection when reachable, otherwise a
compatible Supabase connection) or `DATABASE_URL`. Set the chosen value in your
PowerShell process before running:

```powershell
python -m app.migration_runner up
```

The migration runner uses versioned SQL, checksums, and a transaction. Rollback is
explicit and refuses to remove DropLink data or a managed bucket containing objects:

```powershell
python -m app.migration_runner down
```

Start the local API from `backend/`, loading the root `.env` if used:

```powershell
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --env-file ..\.env
```

In another terminal, run the backend checks from `backend/`:

```powershell
python -m ruff check .
python -m ruff format --check .
python -m pytest
```

The default test run needs no Supabase credentials. Hosted integration tests are
opt-in and restricted by checks to the separately hosted `droplink-dev` project.
Set `DROPLINK_RUN_SUPABASE_INTEGRATION=1` and provide
`DROPLINK_TEST_PROJECT_NAME`, `DROPLINK_TEST_PROJECT_REF`,
`DROPLINK_TEST_DATABASE_URL`, `DROPLINK_TEST_SUPABASE_URL`,
`DROPLINK_TEST_SERVICE_ROLE_KEY`, and `DROPLINK_TEST_STORAGE_BUCKET` in the local
test process. Set `DROPLINK_TEST_ALLOW_EMPTY_ROLLBACK=1` only to exercise rollback;
that test skips if the development schema or bucket is nonempty. Never use
production credentials for these tests.

The liveness endpoint is `http://127.0.0.1:8000/healthz` and returns
`{"status":"ok"}`.

## Security and privacy

Do not commit secrets. Do not store file bytes in the metadata database. Do not expose permanent public object URLs. Enforce expiry at request time, not only through cleanup. Never claim guaranteed permanent deletion without provider evidence.

## Contribution/agent rule

Only one agent owns implementation files at a time. Every completed task must include:
1. summary of changed files,
2. exact commands run,
3. real output and test results,
4. acceptance criteria status,
5. known limitations,
6. a clear stop for user review.

Before moving to another implementation phase, report changed files, actual
verification results, and known limitations, then wait for review.
