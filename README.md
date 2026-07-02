# Credit Union AI Chat — apps

Two-app workspace:

- `api-py/` — Python / FastAPI backend. Calls Azure AI Foundry chat deployments and Azure AI Content Safety, with app-layer PII redaction.
- `web/` — Next.js 16 (App Router, TypeScript, Tailwind). Chat UI with model picker and guardrail badges.

Sessions are persisted server-side via async SQLAlchemy — SQLite for local dev, Azure Database for PostgreSQL in prod (Alembic migrations) — so conversations survive reloads. See `api-py/README.md` for the persistence model.

## What the API does on each chat turn

1. App-layer PII redaction on the latest user turn — local regex (incl. context-anchored DOB) plus Azure AI Language PII detection.
2. Content Safety **AnalyzeText** on the (redacted) prompt — Hate/SelfHarm/Sexual/Violence severities.
3. Content Safety **Prompt Shields** on the prompt — jailbreak detection (raw REST; not in the GA SDK surface yet).
4. If either fires above the configured threshold → block, return a policy message, do not call the model.
5. Otherwise call the selected Foundry deployment.
6. Content Safety **AnalyzeText** on the response — block if any category ≥ threshold.
7. Emit a structured log line per turn (model, redacted categories, block source, token counts). Wire this to Log Analytics in prod.

Auth: `DefaultAzureCredential` by default. For local dev you can put API keys in `.env` instead.

## Run locally

### 1. Configure the API

```powershell
cd apps/api-py
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # then fill in FOUNDRY_*, CONTENT_SAFETY_*, LANGUAGE_*
```

Key settings in `.env`:

- `FOUNDRY_PROJECT_ENDPOINT` — Foundry **project** endpoint for the control plane (keyless; uses `DefaultAzureCredential`). Model calls go through a service-managed Foundry agent per deployed model (Microsoft Agent Framework).
- `FOUNDRY_MODELS` — JSON array of approved `{id, displayName, deploymentName, agentName, agentVersion?, provider?}`. Provision the agents with `api-py/scripts/provision_foundry_agents.py`.
- `CONTENT_SAFETY_ENDPOINT` / `CONTENT_SAFETY_API_KEY` / `CONTENT_SAFETY_BLOCK_SEVERITY_THRESHOLD` — Azure's 0/2/4/6 scale; 4 = block "medium" and above.
- `LANGUAGE_ENDPOINT` / `LANGUAGE_API_KEY` — Azure AI Language PII (optional; falls back to regex-only if unset).

### 2. Start the API

```powershell
uvicorn main:app --host 0.0.0.0 --port 5054 --reload
```

Listens on `http://localhost:5054`. Smoke test:

```powershell
curl http://localhost:5054/api/models
```

### 3. Start the web app

```powershell
cd apps/web
Note: C:\Users\vvashishtha\nodejs\npm.ps1 may need to be unblocked
npm install 
npm run dev

```

Open http://localhost:3000.

## Model approval

Only deployments listed in `FOUNDRY_MODELS` are selectable. Adding a model is a config change, not a code change — fits the "approved catalog" governance model.

## What is intentionally NOT here yet

- **Streaming responses** — request/response only; switch to the OpenAI client's streaming API as the upgrade path.
- **RAG / Azure AI Search** — out of scope for initial launch.

(Persistence and per-user token quotas are now implemented — see `api-py/README.md`.)

## Identity

Two modes, selected by config:

- **Local dev** — API trusts the `X-User-Id` header (`AUTH_DEV_HEADER_ENABLED=true`); web sends whatever you type into the sidebar dev login control (`NEXT_PUBLIC_AUTH_MODE=dev`).
- **Prod (App Service)** — Entra ID via App Service Easy Auth on both tiers (`AUTH_EASY_AUTH_ENABLED=true` on the API, `NEXT_PUBLIC_AUTH_MODE=easyauth` on the web), single shared app registration. API reads UPN + `oid` from the validated `X-MS-CLIENT-PRINCIPAL` header; web forwards the Easy Auth access token as `Authorization: Bearer …`. See `apps/api-py/Deploy.md` §5a and `apps/web/DEPLOY.md` §3a for the cutover.
