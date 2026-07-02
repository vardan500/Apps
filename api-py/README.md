# TcAi Chat API (Python / FastAPI)

FastAPI backend for the Credit Union AI Chat, serving the Next.js frontend in
`apps/web/`.

## Run

```powershell
cd apps/api-py
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # then fill in FOUNDRY_* and CONTENT_SAFETY_*
# Initialize / upgrade the local SQLite database
alembic upgrade head
uvicorn main:app --host 0.0.0.0 --port 5054 --reload
```

Port `5054` is the frontend's `NEXT_PUBLIC_API_BASE` default
(`http://localhost:5054`).

## Routes

- `GET  /healthz`               — liveness
- `GET  /api/models`            — approved-deployment catalog
- `POST /api/chat`              — pre-call PII redact → Content Safety prompt check
                                  (incl. Prompt Shields) → Microsoft Foundry completion
                                  → Content Safety response check; session-aware,
                                  quota-gated. Requires `X-User-Id` in dev.
- `POST /api/sessions`          — create a session
- `GET  /api/sessions`          — list current user's sessions (newest first)
- `GET  /api/sessions/{id}`     — session metadata + full message history
- `PATCH /api/sessions/{id}`    — rename
- `DELETE /api/sessions/{id}`   — soft-delete

## Identity (dev)

Every request to `/api/chat` and `/api/sessions/*` must carry an `X-User-Id`
header in dev mode (`AUTH_DEV_HEADER_ENABLED=true`). The web app stores
this value in `localStorage`. The Entra ID / App Service Easy Auth path is
already implemented in `auth.py:get_current_user` — switching to it is a
**config change, not a code change**: set `AUTH_EASY_AUTH_ENABLED=true` (and
`AUTH_DEV_HEADER_ENABLED=false`) and it reads the validated principal from the
`X-MS-CLIENT-PRINCIPAL` header instead. See `Deploy.md` §5a.

## Sessions

Conversation history lives **server-side**. The client sends only the new
user message plus a `sessionId`; the server loads the last
`SESSION_CONTEXT_MAX_TURNS` turns from storage, runs the guardrail
pipeline on the new message, calls the model, and persists both the user
turn and the assistant reply. If `sessionId` is omitted, a session is
auto-created and its id is returned in the response.

The deprecated `messages[]` request shape is still accepted for one
release (a `Deprecation` response header is set) but is not persisted.

**Per-session turn cap.** A session can hold at most `SESSION_MAX_TURNS`
user turns (default `200`). Once reached, further `POST /api/chat` calls
against that session return **HTTP 409** with
`{"detail": {"code": "session_turn_cap", "cap": N, ...}}`; the audit log
records `blocked_by="session:turn_cap"`. The web UI surfaces this as a
"Session is full" banner and steers the user to **+ New chat**.

**Stored user content is the redacted form.** The server persists the
PII/secret-redacted version of the user message — the same text the model
sees this turn — so PII masked on turn 1 cannot leak back into the
prompt on turn 2. The browser still shows the user their original text;
only the server-side history is redacted.

## System prompt

The prompt that prepends every conversation is composed in code from two
parts:

- `SYSTEM_PROMPT_SAFETY` — operator-tunable via `.env`. Houses the
  safety / "never echo PII" rules and may be customized for compliance
  language.
- An internal **formatting** block (GitHub-Flavored Markdown contract)
  that is appended in code and is intentionally **not** `.env`-bound.
  Stripping it would break the UI's markdown renderer; keeping it
  in-code makes that impossible.

`SYSTEM_PROMPT` is still honored as a synonym for `SYSTEM_PROMPT_SAFETY`
for back-compat. The formatting block is always appended either way.

## Per-user token quotas

Each user has a **daily** and a **monthly** total-token cap
(`DAILY_TOKEN_CAP` / `MONTHLY_TOKEN_CAP`). At 90% of either cap (
`QUOTA_WARN_THRESHOLD`) the chat response carries `quota.warning=true`
and the UI shows a banner. At 100% the request is hard-blocked with
`429` and the JSON body contains the current quota report. Counters
reset by wall-clock window (UTC).

## Persistence: SQLite now, Postgres later

The DB layer is SQLAlchemy 2.x async with Alembic migrations. SQLite is
the local-dev default; the same models, migrations, and store code work
on Postgres unchanged. To switch:

```env
DATABASE_URL=postgresql+asyncpg://user:password@host:5432/tcai
```

then run `alembic upgrade head` against the new database. The dialect-aware
`upsert` helper in `app/db.py` picks the right `INSERT ... ON CONFLICT`
form at runtime; no application code changes.

SQLite is intended for local/dev only — it serializes writers and
doesn't scale to multi-instance deployments.

## Foundry control plane

Model request/response calls go **exclusively through the Foundry control
plane**: a service-managed **Foundry agent per deployed model**, called via the
**Microsoft Agent Framework** (`agent-framework-foundry`, async). Configure the
Foundry **project** endpoint via `FOUNDRY_PROJECT_ENDPOINT`
(`https://<resource>.services.ai.azure.com/api/projects/<project>`).

Each `FOUNDRY_MODELS` entry names the agent that backs it:

- `deploymentName` — the model deployment in the Foundry project.
- `agentName` (+ optional `agentVersion`) — the Foundry agent to call.
- `provider` — optional; `"anthropic"` only gates the refusal-sentinel
  detection (all models call through the same control-plane path).

The agents' instructions/tools/model live server-side in Foundry. Provision one
agent per model (their instructions come from the composed system prompt) before
the app starts:

```
python scripts/provision_foundry_agents.py
```

Re-run it whenever `SYSTEM_PROMPT_SAFETY` changes — the prompt now takes effect
at provisioning time, not per request.

## Auth to Azure

The Foundry control plane is keyless (Entra only). If `CONTENT_SAFETY_API_KEY` /
`LANGUAGE_API_KEY` are unset, those also use `DefaultAzureCredential` (managed
identity in App Service, `az login` locally). Grant the API's identity the
**Azure AI User** role on the Foundry project.
