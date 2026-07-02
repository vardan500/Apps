# Deploying `apps/api-py` to Azure App Service (Python, Linux)

> **Start at [`../DEPLOYMENT.md`](../DEPLOYMENT.md).** That is the current, end-to-end guide
> (both tiers + auth + verification) and ships a one-shot script, `../deploy-all.ps1`.
> This file remains the reference for the **App Service / Oryx / gunicorn** mechanics of the
> API tier and for `deploy.ps1`.
>
> **Auth has changed.** The Entra "Easy Auth" cutover described in **§5a is retired.** The app
> now validates Entra access tokens **in-process** with `fastapi-azure-auth`
> (`AUTH_JWT_ENABLED=true`, `ENTRA_TENANT_ID`, `ENTRA_API_CLIENT_ID`), and the web tier signs in
> with **MSAL** — no App Service Easy Auth. See `../DEPLOYMENT.md` §2 and §7.

FastAPI app, served by `gunicorn` + `uvicorn.workers.UvicornWorker`. Oryx builds on
the server from `requirements.txt`.

---

## 1. One-time: create Azure resources

```powershell
$RG   = "<resource-group>"
$LOC  = "<region>"             # e.g. eastus2
$PLAN = "<plan-name>"
$APP  = "<api-app>"            # globally unique

az group create -n $RG -l $LOC
az appservice plan create -g $RG -n $PLAN --is-linux --sku P1v3
az webapp create -g $RG -p $PLAN -n $APP --runtime "PYTHON:3.12"
az webapp update -g $RG -n $APP --https-only true
```

---

## 2. App settings

All runtime config is loaded by `config.Settings` (pydantic-settings) from process
env, which on App Service maps 1:1 to **App Service → Configuration → Application
settings**. Names are case-insensitive; the table uses the canonical SCREAMING_SNAKE
form. `.env` files are ignored on App Service — set everything below as app settings
(or Key Vault references for secrets).

### Required for App Service (platform)

| Setting                            | Value                                                                                       | Why                                                                       |
| ---------------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| `SCM_DO_BUILD_DURING_DEPLOYMENT`   | `true`                                                                                      | Lets Oryx install `requirements.txt` into `antenv` on the server.         |
| `WEBSITES_PORT`                    | `8000` *(only if the platform default isn't honored)*                                       | Matches the `--bind` in the gunicorn startup command.                     |

Do **not** set `WEBSITE_RUN_FROM_PACKAGE` — it bypasses Oryx and breaks the build
flow. `deploy.ps1` strips it if found.

### Required for the app to start serving

| Setting                | Example                                                                              | Notes                                                                                                                  |
| ---------------------- | ------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| `CORS_ORIGINS`         | `https://<web-app-host>,http://localhost:3000`        | Comma-separated **full origins** (scheme + host, no trailing slash). `apps/web/deploy.ps1` maintains this for you. Used by FastAPI's `CORSMiddleware` when `USE_APP_SERVICE_CORS` is false. |
| `USE_APP_SERVICE_CORS` | `false` *(prod + local dev)* / `true` *(legacy Easy Auth only)*                      | Leave `false` (default). Prod authenticates with MSAL + in-process JWT validation (`AUTH_JWT_ENABLED`), so nothing sits in front of the API — FastAPI's `CORSMiddleware` answers the preflight using `CORS_ORIGINS`, and the App Service platform CORS layer must stay **empty**. Only set `true` for a legacy App Service **Easy Auth** deployment (`AUTH_EASY_AUTH_ENABLED`), where Easy Auth's `Return401` swallows the preflight before FastAPI sees it. See the CORS note below. |
| `FOUNDRY_PROJECT_ENDPOINT` | `https://<resource>.services.ai.azure.com/api/projects/<project>`                | **Required.** Foundry **project** endpoint for the control plane. Keyless — grant the App Service managed identity the *Azure AI User* role on the project. |
| `FOUNDRY_MODELS`       | `[{"id":"gpt-4o","displayName":"GPT-4o","deploymentName":"gpt-4o","agentName":"tcai-gpt-4o"}, …]` | JSON array of `{id, displayName, deploymentName, agentName, agentVersion?, provider?}`. `agentName` is the Foundry agent backing the model (provision with `scripts/provision_foundry_agents.py`); `provider` defaults to `azure_openai`, use `anthropic` for Claude. |
| `DATABASE_URL`         | `postgresql+asyncpg://<user>@<server>.postgres.database.azure.com:5432/<db>`         | Swap from the SQLite default. Omit the password when using AAD/Entra auth.                                             |

### Database (Azure Database for PostgreSQL Flexible Server)

| Setting                          | Default                                              | Notes                                                                                                                       |
| -------------------------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `DATABASE_ECHO`                  | `false`                                              | SQLAlchemy statement logging. Leave off in prod.                                                                            |
| `DATABASE_SSL`                   | `true`                                               | Required by Flexible Server. Only flip off for a local non-TLS Postgres container.                                          |
| `DATABASE_SSL_CA_FILE`           | *(empty)*                                            | Optional pinned CA bundle. Empty = use OS trust store (already trusts the DigiCert roots Azure presents).                   |
| `DATABASE_AUTH_MODE`             | *(empty)*                                            | One of `password`, `entra`, `mixed`. Empty falls back to `DATABASE_ENTRA_AUTH_ENABLED`.                                     |
| `DATABASE_ENTRA_AUTH_ENABLED`    | `false`                                              | Deprecated. `true` behaves like `DATABASE_AUTH_MODE=entra`.                                                                 |
| `DATABASE_ENTRA_SCOPE`           | `https://ossrdbms-aad.database.windows.net/.default` | AAD scope for the Postgres data plane.                                                                                      |
| `DATABASE_POOL_RECYCLE_SECONDS`  | `1800`                                               | Stays under the AAD token lifetime and Flexible Server idle thresholds.                                                     |

Run `alembic upgrade head` once after the first deploy. Either:

```powershell
# Locally, pointed at the prod DB (uses DefaultAzureCredential if entra mode):
$env:DATABASE_URL = "postgresql+asyncpg://<aad-principal>@<server>.postgres.database.azure.com:5432/<db>"
$env:DATABASE_AUTH_MODE = "entra"
alembic upgrade head
```

Or from the App Service container:

```powershell
az webapp ssh -g <resource-group> -n <api-app>
# inside the SSH session:
cd /home/site/wwwroot && source antenv/bin/activate && alembic upgrade head
```

### Optional — Azure AI guardrails

| Setting                                       | Example                                              | Notes                                                                                       |
| --------------------------------------------- | ---------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `CONTENT_SAFETY_ENDPOINT`                     | `https://<cs>.cognitiveservices.azure.com/`          | Azure AI Content Safety resource.                                                            |
| `CONTENT_SAFETY_API_KEY`                      | *(secret)*                                           | Empty = use managed identity.                                                                |
| `CONTENT_SAFETY_BLOCK_SEVERITY_THRESHOLD`     | `4`                                                  | Azure 0/2/4/6 scale; `>=` threshold blocks.                                                  |
| `LANGUAGE_ENDPOINT`                           | `https://<lang>.cognitiveservices.azure.com/`        | Azure AI Language for ML-based PII detection (NER). Empty = regex-only redaction.            |
| `LANGUAGE_API_KEY`                            | *(secret)*                                           | Empty = use managed identity.                                                                |
| `LANGUAGE_PII_SKIP_CATEGORIES`                | `Organization,PersonType,DateTime,Quantity,URL`      | Deny-list of categories the model detects but we don't mask, to avoid over-redaction.        |

### Optional — Session-scoped attachments (Blob Storage)

Without these, attachments fall back to in-memory storage (you'll see
`WARNING:tcai.attachments.blob:No attachment blob backend configured; using in-memory fallback.`
on boot — fine for smoke tests, not for prod).

| Setting                                  | Example                                                                       | Notes                                                                              |
| ---------------------------------------- | ----------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `ATTACHMENT_BLOB_ACCOUNT_URL`            | `https://<storage>.blob.core.windows.net`                                     | Use with managed identity in prod (preferred).                                     |
| `ATTACHMENT_BLOB_CONTAINER`              | `tcai-attachments`                                                            | Container name; auto-created on first write.                                       |
| `ATTACHMENT_BLOB_CONNECTION_STRING`      | *(secret)*                                                                    | Alternative to account URL + MI (e.g. for Azurite in dev).                         |
| `SESSION_ATTACHMENT_MAX_COUNT`           | `25`                                                                          | Per-session ceiling.                                                               |
| `SESSION_ATTACHMENT_TOTAL_BYTES_CAP`     | `5000000`                                                                     | Per-session total.                                                                 |
| `SESSION_ATTACHMENT_CONTEXT_BUDGET_BYTES`| `256000`                                                                      | How many stored bytes get re-injected into the prompt per turn.                    |
| `MAX_ATTACHMENT_COUNT`                   | `5`                                                                           | Per-turn upload limits.                                                            |
| `MAX_ATTACHMENT_BYTES`                   | `256000`                                                                      | Per file.                                                                          |
| `MAX_ATTACHMENTS_TOTAL_BYTES`            | `1000000`                                                                     | Per turn, across all files.                                                        |
| `ALLOWED_ATTACHMENT_EXTENSIONS`          | `.txt,.md,.csv,.json,.log,.tsv,.yaml,.yml`                                    | Plain-text only so guardrails can run over content.                                |

### Optional — Quotas, sessions, identity, audit, prompts

| Setting                                  | Default                                  | Notes                                                                                              |
| ---------------------------------------- | ---------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `DAILY_TOKEN_CAP`                        | `100000`                                 | Per-user; resets at UTC midnight.                                                                  |
| `MONTHLY_TOKEN_CAP`                      | `2000000`                                | Per-user; resets on the 1st (UTC).                                                                 |
| `QUOTA_WARN_THRESHOLD`                   | `0.9`                                    | Fraction of cap that flips `quota.warning=true` in responses.                                      |
| `SESSION_CONTEXT_MAX_TURNS`              | `20`                                     | Recent turns sent to the model per request (full history is still stored).                         |
| `SESSION_MAX_TURNS`                      | `200`                                    | Hard cap; `/api/chat` returns 409 past this.                                                       |
| `SESSION_RETENTION_DAYS`                 | `90`                                     | Used by the future cleanup job.                                                                    |
| `AUTH_DEV_HEADER_ENABLED`                | `true`                                   | **Flip to `false` in prod.** Local-dev seam that trusts `X-User-Id`. Prod identity is MSAL/JWT — see [`../DEPLOYMENT.md`](../DEPLOYMENT.md). |
| `AUDIT_APPINSIGHTS_ENABLED`              | `true`                                   | When App Insights is configured, export each audit event's fields as `audit_`-prefixed `customDimensions` on the `traces` table (queryable in KQL — see [`../DEPLOYMENT.md`](../DEPLOYMENT.md)). Independent of the file sink. |
| `AUDIT_LOG_TO_FILE`                      | `false`                                  | Also persist audit events as JSON-lines (in addition to console). Console sink is always on.       |
| `AUDIT_LOG_FILE_PATH`                    | `logs/audit.jsonl`                       | Used when file sink is enabled.                                                                    |
| `AUDIT_LOG_FILE_MAX_BYTES`               | `10485760`                               | 10 MB before rotation.                                                                             |
| `AUDIT_LOG_FILE_BACKUP_COUNT`            | `5`                                      | Rotated file count.                                                                                |
| `AUDIT_LOG_INCLUDE_PROMPTS`              | `true`                                   | Gates prompt text across **all** sinks (file, console, App Insights). Disable only if downstream storage doesn't meet NCUA retention + access-control reqs. |
| `AUDIT_LOG_INCLUDE_RESPONSES`            | `true`                                   | Same caveat as prompts; gates response text across all sinks.                                       |
| `AUDIT_LOG_MAX_TEXT_CHARS`               | `4000`                                   | Truncation cap on stored prompt/response text.                                                     |
| `LOG_LEVEL`                              | `INFO`                                   | Root logger level (your app's `tcai.*` logs).                                                      |
| `TELEMETRY_LOG_LEVEL`                    | `WARNING`                                | Level for the chatty Azure SDK / OpenTelemetry exporter loggers (e.g. the per-flush "Transmission succeeded" spam on the log stream). Drop to `INFO`/`DEBUG` only to troubleshoot App Insights delivery; does not change what is exported. |
| `SYSTEM_PROMPT_SAFETY` (or `SYSTEM_PROMPT`) | *(built-in CU safety rules)*          | Operator-tunable safety block. Formatting/refusal blocks are intentionally **not** env-bound.      |
| `ANTHROPIC_REFUSAL_REGEX_FALLBACK_ENABLED` | `false`                                | Re-engage the legacy regex refusal detector if Claude ever ignores the sentinel directive.         |

> **Prod identity (MSAL + in-process JWT).** Identity is not configured here — set
> `AUTH_JWT_ENABLED=true` plus `ENTRA_TENANT_ID`, `ENTRA_API_CLIENT_ID`, and
> `ENTRA_API_SCOPE` as documented in [`../DEPLOYMENT.md`](../DEPLOYMENT.md) §2. The
> `AUTH_EASY_AUTH_ENABLED` / `AUTH_EASY_AUTH_HEADER` settings still exist in `config.py`
> only as a legacy App Service Easy Auth fallback (see the CORS note above).

### Setting them in one shot

```powershell
# Identity vars (AUTH_JWT_ENABLED, ENTRA_*) are set separately — see ../DEPLOYMENT.md §2.
az webapp config appsettings set -g <resource-group> -n <api-app> --settings `
  SCM_DO_BUILD_DURING_DEPLOYMENT=true `
  CORS_ORIGINS="https://<web-app-host>,http://localhost:3000" `
  FOUNDRY_PROJECT_ENDPOINT="https://<resource>.services.ai.azure.com/api/projects/<project>" `
  FOUNDRY_MODELS='[{"id":"gpt-4o","displayName":"GPT-4o","deploymentName":"gpt-4o","agentName":"tcai-gpt-4o"}]' `
  DATABASE_URL="postgresql+asyncpg://<aad-principal>@<server>.postgres.database.azure.com:5432/<db>" `
  DATABASE_AUTH_MODE=entra `
  ATTACHMENT_BLOB_ACCOUNT_URL="https://<storage>.blob.core.windows.net" `
  AUTH_DEV_HEADER_ENABLED=false
```

For secrets (`*_API_KEY`, connection strings) prefer Key Vault references:
`@Microsoft.KeyVault(SecretUri=https://<kv>.vault.azure.net/secrets/<name>/)`.

### CORS in production

Prod authenticates with **MSAL in the browser + in-process JWT validation**
(`AUTH_JWT_ENABLED`, validated by `fastapi-azure-auth`). There is **no App
Service Easy Auth** in front of the API, so nothing intercepts the browser's
`OPTIONS` preflight before it reaches FastAPI. FastAPI's `CORSMiddleware`
answers the preflight directly using `CORS_ORIGINS`.

Therefore:

- Keep `USE_APP_SERVICE_CORS=false` (FastAPI owns CORS).
- Keep the **App Service platform CORS layer empty** — if it has any origins it
  disables the middleware and/or emits duplicate `Access-Control-Allow-*`
  headers, which breaks the browser check (this surfaces as a `405` on the
  `OPTIONS` preflight when the middleware is off and no platform origin matches).

`apps/api-py/deploy.ps1` and `apps/web/deploy.ps1` both assert
`USE_APP_SERVICE_CORS=false` and clear any stale platform-CORS origins on every
deploy, so a standalone deploy self-heals an app left in the legacy state.
`apps/web/deploy.ps1` also maintains `CORS_ORIGINS`. To reset a live app by hand:

```powershell
az webapp config appsettings set -g <resource-group> -n <api-app> `
    --settings USE_APP_SERVICE_CORS=false -o none
$cur = az webapp cors show -g <resource-group> -n <api-app> --query allowedOrigins -o tsv
if ($cur) { az webapp cors remove -g <resource-group> -n <api-app> --allowed-origins $cur.Split("`n") -o none }
```

> **Legacy App Service Easy Auth only:** if you instead front the API with App
> Service Easy Auth (`AUTH_EASY_AUTH_ENABLED`, `--unauthenticated-client-action
> Return401`), the platform short-circuits the unauthenticated preflight before
> FastAPI sees it. In that case — and only that case — set
> `USE_APP_SERVICE_CORS=true` and add the web origin with
> `az webapp cors add ... --allowed-origins "https://<web-app-host>"`
> so the platform layer answers the preflight ahead of Easy Auth.

### Set the startup command

```powershell
az webapp config set -g <resource-group> -n <api-app> `
  --startup-file "gunicorn --bind=0.0.0.0:8000 --timeout 600 --workers 2 -k uvicorn.workers.UvicornWorker main:app"
```

> The repo also ships a `startup.sh` with the equivalent invocation. App
> Service ignores it in favor of the `--startup-file` setting above —
> `startup.sh` is kept as parity reference (e.g., for `docker run` /
> `gunicorn` locally). Don't rely on it for App Service startup.

---

## 3. Deploy

### Option A — `deploy.ps1` (recommended)

`apps/api-py/deploy.ps1` automates everything in sections 2 and the zip/deploy
steps below: it sets `SCM_DO_BUILD_DURING_DEPLOYMENT`, removes any stale
`WEBSITE_RUN_FROM_PACKAGE`, pins the runtime to `PYTHON|3.12`, sets the gunicorn
startup command, asserts `USE_APP_SERVICE_CORS=false`, optionally merges
`CORS_ORIGINS` and clears any stale App Service platform-CORS origins, builds a
clean zip with `[System.IO.Compression.ZipFile]` (so `.deployment` is
preserved), deploys via `az webapp deploy`, restarts, tails logs, and polls
`/healthz` until it returns 200.

> **Out of scope for `deploy.ps1`:** Entra app registration / sign-in
> configuration. CORS is fully handled (FastAPI owns it; the script keeps
> `USE_APP_SERVICE_CORS=false` and the platform-CORS layer empty — see the
> *CORS in production* note in Section 2). The legacy App Service Easy Auth
> cutover (`USE_APP_SERVICE_CORS=true` + `az webapp cors add`) is only needed if
> you front the API with Easy Auth.

```powershell
cd apps\api-py
./deploy.ps1 -ResourceGroup <resource-group> -ApiApp <api-app>
```

Useful parameters:

| Parameter              | Default                  | Purpose                                                  |
| ---------------------- | ------------------------ | -------------------------------------------------------- |
| `-ExtraCorsOrigins`    | `http://localhost:3000`  | Origins to merge into the existing `CORS_ORIGINS` value. |
| `-SkipCors`            | off                      | Don't touch `CORS_ORIGINS` (web deploy script owns it).  |
| `-SkipStartupCommand`  | off                      | Leave the existing startup command in place.             |
| `-TailSeconds`         | `60`                     | Stream logs for N seconds after deploy. `0` disables.    |
| `-HealthProbeAttempts` | `30`                     | `/healthz` poll attempts (20s apart). First boot is slow.|

### Option B — manual zip + deploy

```powershell
cd apps\api-py

# Don't ship the local venv
Remove-Item -Recurse -Force .\.venv, .\__pycache__, .\logs -ErrorAction SilentlyContinue

# Use .NET ZipFile so dotfiles (.deployment) are preserved
$zip = "$env:TEMP\api-deploy.zip"
Remove-Item $zip -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory((Get-Location).Path, $zip)

az webapp deploy -g <resource-group> -n <api-app> --src-path $zip --type zip
```

Then restart and tail logs:

```powershell
az webapp restart  -g <resource-group> -n <api-app>
az webapp log tail -g <resource-group> -n <api-app>
```

> First boot can take **up to ~15 minutes** while Oryx builds the venv and downloads
> wheels. A second restart is sometimes needed. `deploy.ps1` already accounts for
> this in its `/healthz` probe loop.

---

## 4. Healthy startup log (reference)

```
Site's appCommandLine: gunicorn --bind=0.0.0.0:8000 --timeout 600 --workers 2 -k uvicorn.workers.UvicornWorker main:app
Launching oryx with: create-script -appPath /home/site/wwwroot ... -virtualEnvName antenv ...
Found build manifest file at '/home/site/wwwroot/oryx-manifest.toml'. Deserializing it...
Using packages from virtual environment antenv located at /tmp/.../antenv.
[INFO] Starting gunicorn 24.1.1
[INFO] Listening at: http://0.0.0.0:8000
[INFO] Using worker: uvicorn.workers.UvicornWorker
[INFO] Booting worker with pid: 1891
[INFO] Booting worker with pid: 1892
[INFO] Started server process [1892]
[INFO] Application startup complete.
```

The `WARNING:tcai.attachments.blob:No attachment blob backend configured; using
in-memory fallback.` line is expected in environments where attachment blob storage
hasn't been wired up; set `ATTACHMENT_BLOB_ACCOUNT_URL` (prod) or
`ATTACHMENT_BLOB_CONNECTION_STRING` (Azurite) to persist attachments.

---

## 5. Lock down for production (NCUA posture)

### 5a. Entra ID identity — retired

> **Retired.** App Service Easy Auth is no longer used. Prod authenticates with **MSAL
> in the browser + in-process JWT validation** (`fastapi-azure-auth`). Configure it via
> the API settings `AUTH_JWT_ENABLED`, `ENTRA_TENANT_ID`, `ENTRA_API_CLIENT_ID`,
> `ENTRA_API_SCOPE` and the matching web `NEXT_PUBLIC_ENTRA_*` settings — see
> [`../DEPLOYMENT.md`](../DEPLOYMENT.md) §2 (API identity settings) and §7 (Entra app
> registration). The `AUTH_EASY_AUTH_ENABLED` / `AUTH_EASY_AUTH_HEADER` settings remain in
> `config.py` only as a legacy fallback.

> Migrating rows created under the old dev `X-User-Id` seam to UPN identities is a one-off
> handled by `python -m scripts.migrate_user_ids --map mapping.json [--apply]` (idempotent;
> rewrites `sessions`, `session_attachments`, and `usage_counters`).

### 5b. Network and diagnostics

```powershell
$RG = "<resource-group>"; $APIAPP = "<api-app>"
az webapp vnet-integration add -g $RG -n $APIAPP --vnet <vnet> --subnet <subnet>
az monitor diagnostic-settings create -n api-to-la `
  --resource $(az webapp show -g $RG -n $APIAPP --query id -o tsv) `
  --workspace <law-resource-id> `
  --logs    '[{"category":"AppServiceConsoleLogs","enabled":true},{"category":"AppServiceHTTPLogs","enabled":true}]' `
  --metrics '[{"category":"AllMetrics","enabled":true}]'
```

---

## Gotchas

- **CORS errors from the web app** → `CORS_ORIGINS` doesn't include the web's full
  origin (including `https://`). It's comma-separated; trailing slashes will not match.
- **CORS preflight `405 Method Not Allowed`** (JWT/MSAL prod) → the API has
  `USE_APP_SERVICE_CORS=true`, which disables FastAPI's `CORSMiddleware`, so nothing
  answers the `OPTIONS` preflight (the route only handles `GET`). Set
  `USE_APP_SERVICE_CORS=false` and clear the platform-CORS layer — see *CORS in
  production* in Section 2. Re-running `deploy.ps1` fixes this automatically.
- **CORS preflight 401 after enabling legacy Easy Auth** → `Return401` blocks the
  unauthenticated `OPTIONS` preflight before FastAPI sees it. Only in that mode, set
  `USE_APP_SERVICE_CORS=true` and configure origins via `az webapp cors add`
  (see *CORS in production* in Section 2).
- **Long first boot** — Oryx compiles wheels in `antenv`. Up to 15 minutes is normal;
  if it never finishes, check `requirements.txt` for native deps that need build tools.
- **`Compress-Archive` drops dotfiles** (`.deployment`, `.env.example`). Use the
  `[System.IO.Compression.ZipFile]` snippet above.
- **Never zip `.venv`** — it'll fail to import on the server (wrong arch/Python).
- **`.env` should not be deployed.** Configure secrets via App Service settings or
  Key Vault references instead.
- **Startup command must be set explicitly** — App Service doesn't auto-detect
  gunicorn invocation for FastAPI.
