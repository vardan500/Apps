# AI Concierge — Azure Deployment Guide

End-to-end guide to deploy the two-tier app (FastAPI API + Next.js web) to **Azure App Service**
with **Entra ID auth done in the application** (MSAL in the browser, `fastapi-azure-auth` in the
API). Written so it works in **any** subscription / resource group / region with **your own**
resource names — nothing is hard-coded.

The companion script **`deploy-all.ps1`** automates every step below and verifies the result.

---

## 1. Architecture

```
Browser ──(MSAL: auth code + PKCE)──► Entra ID ──► access token (aud = API app id, v2)
   │                                                        │
   │  Authorization: Bearer <token>                         │
   ▼                                                        ▼
Next.js web (App Service, Node 24)  ──HTTPS──►  FastAPI API (App Service, Python 3.12)
                                                   │  validates JWT (fastapi-azure-auth)
                                                   ├─► Microsoft Foundry (GPT / Claude)
                                                   ├─► Azure AI Content Safety + Language (optional)
                                                   ├─► Azure Storage Blob (attachments, optional)
                                                   └─► Azure Database for PostgreSQL (sessions)
Observability: App Insights ◄── API telemetry ;  diagnostic settings ──► Log Analytics
```

| Component | Resource | Notes |
|---|---|---|
| API | App Service Linux `PYTHON\|3.12` | gunicorn + uvicorn worker, port 8000 |
| Web | App Service Linux `NODE\|24-lts` | Next.js SSR, `next start` |
| Compute | One App Service Plan (**B2** Linux) | hosts both apps |
| Models | Microsoft Foundry (reuse existing) | `FOUNDRY_MODELS` JSON catalog |
| DB | PostgreSQL Flexible Server (reuse existing) | `DATABASE_AUTH_MODE=mixed`, TLS on |
| Identity | **One Entra app registration** | SPA client + exposed API scope, v2 tokens |
| Observability | Log Analytics + App Insights | App Insights wired to the API |

### Why not App Service "Easy Auth"?
We deliberately do auth **in the app**:
- `fastapi-azure-auth` validates the bearer token in-process, so **rejection reasons appear in the
  API's own logs / Application Insights** (Easy Auth is a black box on Linux — its errors aren't in
  the app logs, and the Entra sign-in logs require Entra **Premium P1**).
- MSAL errors surface directly in the **browser console**.
This made a real bug (see §7) diagnosable in minutes instead of being invisible.

---

## 2. Identity model (read this once)

There are **two** tokens. Don't confuse their audiences:

| Token | Purpose | `aud` |
|---|---|---|
| **id_token** | signs the user into the SPA | the **client id** (bare GUID) |
| **access_token** | sent web→API as `Bearer` | the **API resource** you requested |

- The SPA requests scope **`api://<appId>/user_impersonation`** → that sets the access token's `aud`.
- The app registration's **`requestedAccessTokenVersion = 2`** makes that `aud` the **bare GUID**
  (v2), which is what `fastapi-azure-auth` validates (`aud == app_client_id`, `iss == .../v2.0`).
- We use **one** app registration as both the SPA client and the API resource. It is
  **pre-authorized to its own scope** so there is **no consent prompt**. (A separate API app
  registration also works and is the more "textbook" split — see §7.)
- **No client secret is needed** — MSAL is a public client (PKCE) and the API only validates JWTs.

---

## 3. Prerequisites

- **Azure CLI** (`az`) logged in: `az login`; set the subscription: `az account set --subscription <id>`.
- Rights to **create an Entra app registration** and (optionally) **create a test user** in the tenant.
- **PowerShell 7+** (the script is PowerShell).
- **Python 3.12** + **Node 24** locally (only needed for the DB migration step / optional local run).
- **Existing** resources you will reuse (created outside this guide):
  - A **Microsoft Foundry** resource with model deployments → endpoint + key (or use managed identity).
  - *(optional)* Content Safety and Language resources → endpoints + keys.
  - A **PostgreSQL Flexible Server** with a database, **TLS on**, and **both Postgres + Entra auth**
    enabled (for `DATABASE_AUTH_MODE=mixed`). Public network access on, or VNet-integrate the apps.

---

## 4. What the script creates vs. reuses

**Creates:** resource group (if missing), App Service Plan (B2), API + web App Services, system-assigned
managed identities, Log Analytics workspace, Application Insights, the Entra app registration (SPA
redirect + exposed scope + v2 tokens + self pre-authorization), diagnostic settings, and (optionally)
a native **test member** user.

**Reuses (you supply):** Foundry, Content Safety, Language, PostgreSQL.

---

## 5. Run it

1. Open `apps/deploy-all.ps1`, edit the **CONFIG** block at the top (resource group, region, a unique
   name prefix, and the connection details for your Foundry / Postgres / etc.).
2. Run the whole thing, or paste it **region by region** in VS Code / PowerShell:
   ```powershell
   az login
   az account set --subscription "<your-sub-id>"
   ./apps/deploy-all.ps1
   ```
3. Each `#region` prints a banner and is independently re-runnable (idempotent where Azure allows).

The script ends with a **verification** section (see §6).

---

## 6. Verification (also automated at the end of the script)

1. **API health:** `GET https://<api>.azurewebsites.net/healthz` → `200 {"status":"ok"}`.
   A 200 also proves the **Entra JWKS loaded at startup** (the API fails to boot if the
   `ENTRA_*` settings are wrong).
2. **AuthN enforced:** `GET /api/sessions` with **no** token → `401 {"detail":"Missing or invalid
   bearer token"}` (that's the app's own validator — a clean, debuggable error).
3. **CORS:** preflight `OPTIONS /api/sessions` from the web origin → `200` with
   `Access-Control-Allow-Origin: https://<web>` and `Authorization` allowed.
4. **Web up:** `GET https://<web>.azurewebsites.net/` → `200` (the SPA loads; MSAL handles login client-side).
5. **End-to-end token test (optional, no browser):** with a **native member** test user, the script
   does a ROPC token request for `api://<appId>/user_impersonation`, asserts the token has
   `aud=<appId>`, `iss=.../v2.0`, `scp=user_impersonation`, then calls `GET /api/sessions` with it and
   expects **200**. This proves Entra → API (`fastapi-azure-auth`) → Postgres works.
6. **Browser smoke test:** open the web URL, sign in with a **native member** account, send a chat
   message, confirm a model reply. (MSAL token → API → Foundry → Postgres.)

---

## 7. Gotchas & lessons (do not skip)

- **Sign in with a NATIVE MEMBER, not a guest.** Entra returns
  `AADSTS40016 / access_denied` when a **guest / personal Microsoft account** requests a **custom
  `api://` scope**. Use a member of the tenant (the script can create `tester@<tenant>.onmicrosoft.com`).
  This single fact was the root cause of a long auth debugging session — both MSAL **and** Easy Auth
  fail the same way for a guest.
- **`requestedAccessTokenVersion` must be `2`.** `fastapi-azure-auth` (SingleTenant) expects a v2
  token (`iss = .../v2.0`, `aud = <appId>` GUID). v1 tokens (`aud = api://<appId>`) are rejected.
- **`NEXT_PUBLIC_*` are build-time.** Changing the tenant/client/scope/API-base requires a **web
  rebuild + redeploy** (the script always rebuilds via Oryx).
- **CORS is owned by FastAPI** (`USE_APP_SERVICE_CORS=false`). Do **not** also set App Service CORS
  (`az webapp cors`) — two layers emit duplicate `Access-Control-Allow-Origin` and the browser rejects it.
- **First Oryx boot is slow** (Python wheels / `next build`); the `az webapp deploy` call may return a
  **504 GatewayTimeout while the build continues server-side and succeeds**. Don't treat the 504 as
  failure — check the real status at `https://<webapp>.scm.azurewebsites.net/api/deployments/latest`
  (`status: 4` = Success, `3` = Failed). The web `deploy.ps1` deploys with `--async true` and polls
  this endpoint; the health probe also accounts for the slow first boot.
- **Web startup command must be exactly `npm start`.** Azure's generated `startup.sh` already
  `cd`s into `/home/site/wwwroot`; a custom `cd /home/site/wwwroot && npm start` becomes a malformed
  command that runs npm from `/` and fails with `ENOENT ... open '/package.json'` — the same symptom
  as an empty wwwroot. See `apps/web/DEPLOY.md` Gotchas.
- **DB migration is manual-ish:** the app does **not** auto-create tables. Run `alembic upgrade head`
  against Postgres once (the script does this; your runner IP must be allowed by the Postgres firewall,
  which the script adds temporarily).
- **`.env` never ships.** `api-py/deploy.ps1` stages a clean copy and aborts if `.env` is in the zip.

---

## 8. Deploying to a different tenant (incl. Okta)

- **Okta federated *into* Entra** (Okta is the upstream IdP, the tenant is still Entra): **works with
  no code change.** MSAL hits Entra, Entra bounces the user to Okta, Entra still issues the token. The
  API sees a normal Entra v2 token. Just ensure those users are **members** (not guests).
- **Okta as a *direct* OIDC IdP** (no Entra): **not as-is.** You'd point MSAL at Okta (generic OIDC)
  and replace `fastapi-azure-auth` with a generic JWT validator using Okta's issuer + JWKS. Same app
  shape, different issuer/library.
- **Per-tenant changes** (config, not code): register the app (or make it multi-tenant), then update
  API settings `ENTRA_TENANT_ID` / `ENTRA_API_CLIENT_ID`, web settings `NEXT_PUBLIC_ENTRA_*`, add the
  new web origin as a **SPA redirect URI**, and add the web origin to `CORS_ORIGINS`.

---

## 9. App settings reference

**API** (App Service application settings):

| Setting | Example | Notes |
|---|---|---|
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` | Oryx build |
| `WEBSITES_PORT` | `8000` | gunicorn port |
| `AUTH_JWT_ENABLED` | `true` | validate Entra JWT in-app |
| `AUTH_EASY_AUTH_ENABLED` / `AUTH_DEV_HEADER_ENABLED` | `false` / `false` | other modes off |
| `ENTRA_TENANT_ID` | `<tenant guid>` | token issuer tenant |
| `ENTRA_API_CLIENT_ID` | `<app id>` | expected token audience |
| `ENTRA_API_SCOPE` | `user_impersonation` | exposed scope name |
| `FOUNDRY_PROJECT_ENDPOINT` | `https://<res>.services.ai.azure.com/api/projects/<project>` | **required** — Foundry control plane (app fails to start without it). Keyless: grant the API MI the *Azure AI User* role on the project. |
| `FOUNDRY_MODELS` | `[{"id":"gpt-4.1",...,"agentName":"tcai-gpt-4.1"}]` | approved model catalog (JSON); each model names its Foundry agent (`agentName`, optional `agentVersion`) |
| `DATABASE_URL` | `postgresql+asyncpg://user:pwd@host:5432/db` | Postgres |
| `DATABASE_AUTH_MODE` / `DATABASE_SSL` | `mixed` / `true` | Azure PG needs TLS |
| `CORS_ORIGINS` | `https://<web>.azurewebsites.net` | comma-separated, full origins |
| `USE_APP_SERVICE_CORS` | `false` | FastAPI owns CORS |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | `InstrumentationKey=...` | telemetry |
| `AUDIT_APPINSIGHTS_ENABLED` | `true` | export audit events to App Insights (see below) |
| `AUDIT_LOG_INCLUDE_PROMPTS` / `_INCLUDE_RESPONSES` | `true` | also gate prompt/response text in the App Insights export |
| *(optional)* `CONTENT_SAFETY_ENDPOINT`/`_API_KEY`, `LANGUAGE_ENDPOINT`/`_API_KEY` | | guardrails |

#### Provision the Foundry agents

The app calls a service-managed **Foundry agent per deployed model** — those agents
must exist before the app starts. From `api-py/` (with the same `FOUNDRY_PROJECT_ENDPOINT`
+ `FOUNDRY_MODELS` env and Entra creds holding the *Azure AI User* role on the project):

```
python scripts/provision_foundry_agents.py
```

It creates/updates one agent per model, seeding each agent's instructions from the
composed system prompt (`SYSTEM_PROMPT_SAFETY` + the built-in formatting block, plus
the Anthropic refusal contract for Claude). Re-run it whenever the system prompt changes.

#### Querying audit events in App Insights

When `APPLICATIONINSIGHTS_CONNECTION_STRING` is set (and `AUDIT_APPINSIGHTS_ENABLED=true`),
each per-request audit event lands in the **`traces`** table with every field exposed as an
`audit_`-prefixed `customDimensions` key — individually queryable in KQL. (App Insights stores
all customDimensions as strings, so cast with `tostring()` / `toint()`.) Example:

```kql
traces
| where customDimensions.audit_event_type == "chat"
| where customDimensions.audit_blocked_by != "none"
| project timestamp,
          user      = tostring(customDimensions.audit_user),
          model     = tostring(customDimensions.audit_model_id),
          blockedBy = tostring(customDimensions.audit_blocked_by),
          ptok      = toint(customDimensions.audit_prompt_tokens)
| order by timestamp desc
```

**Web** (build-time `NEXT_PUBLIC_*` + Oryx):

| Setting | Example |
|---|---|
| `SCM_DO_BUILD_DURING_DEPLOYMENT` / `NPM_CONFIG_PRODUCTION` / `NODE_ENV` | `true` / `false` / `production` |
| `NEXT_PUBLIC_API_BASE` | `https://<api>.azurewebsites.net` |
| `NEXT_PUBLIC_AUTH_MODE` | `easyauth` *(means "Entra via MSAL"; `dev` = local X-User-Id)* |
| `NEXT_PUBLIC_ENTRA_CLIENT_ID` | `<app id>` |
| `NEXT_PUBLIC_ENTRA_TENANT_ID` | `<tenant guid>` |
| `NEXT_PUBLIC_ENTRA_API_SCOPE` | `api://<app id>/user_impersonation` |

---

## 10. Managed identity of the API → Postgres (passwordless)

`deploy-all.ps1` **region 07b** automates this: it creates the AAD principal role
for the API web app's managed identity on the Flexible Server and grants DML on
`$PgDatabase`. The runner's `az` user must be the server's **Microsoft Entra
admin** and `psql` must be on PATH. The app then uses `DATABASE_AUTH_MODE=entra`
(no password) with the DATABASE_URL **user segment equal to the API web app name**:

```
DATABASE_URL      = postgresql+asyncpg://wa-aiconcierge-api-<suffix>@<server>.postgres.database.azure.com:5432/postgres
DATABASE_AUTH_MODE = entra
```

If you need to run it by hand (e.g. from Azure Cloud Shell as the admin account):

```sql
-- connect as the Entra admin
-- psql "host=<server>.postgres.database.azure.com port=5432 dbname=postgres user=<admin-upn> sslmode=require"

-- register the API managed identity as a Postgres role ("<oid>" = API MI object id)
SELECT * FROM pgaadauth_create_principal_with_oid('wa-aiconcierge-api-<suffix>', '<api-mi-object-id>', 'service', false, false);

GRANT CONNECT ON DATABASE postgres TO "wa-aiconcierge-api-<suffix>";
GRANT USAGE ON SCHEMA public TO "wa-aiconcierge-api-<suffix>";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "wa-aiconcierge-api-<suffix>";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO "wa-aiconcierge-api-<suffix>";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "wa-aiconcierge-api-<suffix>";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "wa-aiconcierge-api-<suffix>";

-- verify
\dp public.sessions
```
</content>
