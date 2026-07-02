# Deploying `apps/web` to Azure App Service (Node 24, Linux)

> **Start at [`../DEPLOYMENT.md`](../DEPLOYMENT.md).** That is the current, end-to-end guide
> (both tiers + auth + verification) and ships a one-shot script, `../deploy-all.ps1`.
> This file remains the reference for the **App Service / Oryx / `next build`** mechanics of the
> web tier and for `deploy.ps1`.
>
> **Auth has changed.** The Entra "Easy Auth" cutover in **§3a is retired.** The web now signs in
> with **MSAL** (`@azure/msal-browser`) and forwards a bearer token to the API; set
> `NEXT_PUBLIC_ENTRA_CLIENT_ID`, `NEXT_PUBLIC_ENTRA_TENANT_ID`, and `NEXT_PUBLIC_ENTRA_API_SCOPE`
> (build-time). `NEXT_PUBLIC_AUTH_MODE=easyauth` now selects **MSAL**, not App Service Easy Auth.
> See `../DEPLOYMENT.md` §2 and §7.

The supported path is **`deploy.ps1`** in this folder. It encodes every lesson learned
during the initial deploy. Read this doc first, then run the script.

> Do **not** use VS Code's right-click "Deploy to Web App" for this app. In our
> experience it left `/home/site/wwwroot` containing only `hostingstart.html` and the
> container fell back to running `npm start` from `/`, producing
> `ENOENT: no such file or directory, open '/package.json'`. Use `az webapp deploy`.

---

## 0. One-time: create Azure resources

```powershell
$RG   = "<resource-group>"
$LOC  = "<region>"             # e.g. eastus2
$PLAN = "<plan-name>"
$APP  = "<web-app>"            # globally unique

az group create -n $RG -l $LOC
az appservice plan create -g $RG -n $PLAN --is-linux --sku <sku>
az webapp create -g $RG -p $PLAN -n $APP --runtime "NODE:24-lts"
az webapp update -g $RG -n $APP --https-only true
```

Verify Node 24 is available in your region:

```powershell
az webapp list-runtimes --os linux | Select-String "NODE:24"
```

If not, substitute `NODE:22-lts` everywhere (Next.js 16 is officially tested on
Node 20.9+/22.x; Node 24 works but smoke-test before promoting past dev).

---

## 1. Deploy

From `apps/web`:

```powershell
cd apps\web
./deploy.ps1 `
  -ResourceGroup <resource-group> `
  -WebApp <web-app> `
  -ApiApp <api-app> `
  -ApiBaseUrl https://<api-host>
```

The script:

1. **Sets web app settings** (idempotent):
   - `SCM_DO_BUILD_DURING_DEPLOYMENT=true` — Oryx runs `npm install` + `next build` server-side
   - `NPM_CONFIG_PRODUCTION=false` — installs devDependencies (Tailwind, PostCSS, TS) needed at build time
   - `NODE_ENV=production` — runtime production mode
   - `NEXT_PUBLIC_API_BASE=<ApiBaseUrl>` — baked into the client bundle at build time; **must include `https://`**
   - `NEXT_PUBLIC_AUTH_MODE=easyauth` — switches the client from the dev `X-User-Id` seam to Easy Auth + bearer tokens. Override with `-AuthMode dev` only for a non-prod slot you intentionally want to run unauthenticated.
   - Deletes any stale `WEBSITE_RUN_FROM_PACKAGE`
   - Startup command: **exactly** `npm start` (not `cd /home/site/wwwroot && npm start` — see Gotchas), runtime: `NODE|24-lts`
2. **Updates API CORS** — appends the web's default hostname (plus `localhost:3000`) to the API's `CORS_ORIGINS` app setting (for FastAPI's middleware / local dev), and syncs the same non-localhost origins into App Service's built-in CORS (`az webapp cors`) so unauthenticated preflight OPTIONS succeed in front of Easy Auth. Skip with `-SkipApiCors`.
3. **Builds the zip** — cleans `node_modules`/`.next`, then uses `[System.IO.Compression.ZipFile]` (not `Compress-Archive`, which silently drops dotfiles such as `.deployment`).
4. **Deploys** with `az webapp deploy --type zip --async true`, then **polls the Kudu deployment status** (`/api/deployments/latest`) until it reports success (`status: 4`) or failure (`status: 3`). A *synchronous* deploy can return **504 GatewayTimeout** on this app's ~4-min Oryx build even though the build succeeds — so the script can't trust the CLI exit code and polls instead.
5. **Verifies** — tails logs, polls the public URL for HTTP 200.

Options:

- `-SkipApiCors` — don't touch the API
- `-TailSeconds 0` — skip log tailing
- `-ExtraCorsOrigins @("https://app.example.com")` — additional CORS origins

---

## 2. Manual deploy (if you need to bypass the script)

```powershell
cd apps\web

az webapp config appsettings set -g <resource-group> -n <web-app> --settings `
  SCM_DO_BUILD_DURING_DEPLOYMENT=true `
  NPM_CONFIG_PRODUCTION=false `
  NODE_ENV=production `
  NEXT_PUBLIC_API_BASE="https://<api-host>"

az webapp config set -g <resource-group> -n <web-app> --startup-file "npm start"
#az webapp config set -g <resource-group> -n <web-app> --linux-fx-version "NODE|24-lts"

Remove-Item -Recurse -Force .\node_modules, .\.next -ErrorAction SilentlyContinue
$zip = "$env:TEMP\web-deploy.zip"
Remove-Item $zip -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory((Get-Location).Path, $zip)

az webapp deploy -g <resource-group> -n <web-app> --src-path $zip --type zip --async true --track-status true --timeout 1800

az webapp log tail -g <resource-group> -n <web-app>  #Run on separate window - gives cues for deployment issues
```

---

## 3. Lock down for production (NCUA posture)

### 3a. Entra ID identity (App Service Easy Auth)

Both the web and the API trust the same Entra app registration (created in
`apps/api-py/Deploy.md` §5a). The web requires sign-in, reads the API
access token from `/.auth/me`, and forwards it as
`Authorization: Bearer <token>` on every API call.

```powershell
$RG     = "<resource-group>"
$WEBAPP = "<web-app>"
$APP_ID = "<client id from the shared app registration>"
$TENANT = az account show --query tenantId -o tsv
$APP_URI = "api://$APP_ID"   # API audience the web requests a token for

# Turn Easy Auth on and force unauthenticated users to the Entra sign-in page.
az webapp auth update -g $RG -n $WEBAPP --enabled true `
    --action RedirectToLoginPage `
    --unauthenticated-client-action RedirectToLoginPage `
    --token-store true
az webapp auth microsoft update -g $RG -n $WEBAPP `
    --client-id $APP_ID `
    --tenant-id $TENANT `
    --issuer "https://sts.windows.net/$TENANT/"

# Ask Entra for an access token audienced for the API (so /.auth/me returns
# an access_token the web can forward as a Bearer to FastAPI). The exact
# CLI shape varies by az version; the equivalent ARM property is
# `identityProviders.azureActiveDirectory.login.loginParameters` =
#   ["scope=$APP_URI/.default openid profile offline_access"].
az webapp auth update -g $RG -n $WEBAPP `
    --set "properties.identityProviders.azureActiveDirectory.login.loginParameters=['scope=$APP_URI/.default openid profile offline_access']"
```

Then make sure the build is using the right client bundle:

```powershell
az webapp config appsettings set -g $RG -n $WEBAPP --settings `
    NEXT_PUBLIC_AUTH_MODE=easyauth
```

`deploy.ps1 -AuthMode easyauth` does this for you (default). After redeploy,
the sidebar dev login control is hidden; the user signs in with Entra and a
"Sign out" link appears in its place.

**Validate**

1. Browse the web URL → forced to Entra sign-in.
2. After sign-in, the sidebar shows your UPN; sessions load.
3. Open DevTools → Network: API requests carry `Authorization: Bearer …`.
4. Hit the API directly without a token → 401 from Easy Auth (never reaches FastAPI).

### 3b. Network and diagnostics

```powershell
# Private networking
az webapp vnet-integration add -g $RG -n $APP --vnet <vnet> --subnet <subnet>

# Diagnostics → Log Analytics (7-year retention workspace)
az monitor diagnostic-settings create -n web-to-la `
  --resource $(az webapp show -g $RG -n $APP --query id -o tsv) `
  --workspace <law-resource-id> `
  --logs    '[{"category":"AppServiceConsoleLogs","enabled":true},{"category":"AppServiceHTTPLogs","enabled":true}]' `
  --metrics '[{"category":"AllMetrics","enabled":true}]'
```

---

## Gotchas (every one of these bit us)

- **`az webapp deploy` returns 504 GatewayTimeout but the build actually succeeds.** A synchronous deploy waits for Oryx to finish; this app's server build is ~4 min and the SCM gateway times out at ~230s, so the CLI prints `ERROR: ... Status Code: 504, 504.0 GatewayTimeout` while the build keeps running and **completes successfully**. Do not assume failure. Check the real status at `https://<webapp>.scm.azurewebsites.net/api/deployments/latest` — `status: 4` = Success, `status: 3` = Failed. The script now deploys with `--async true` and polls this endpoint so the timeout no longer aborts a good build.
- **Startup command must be exactly `npm start` — never `cd /home/site/wwwroot && npm start`.** Azure's generated `/opt/startup/startup.sh` already runs `cd /home/site/wwwroot` before your command. Adding your own `cd` makes Azure emit the malformed line `PATH="$PATH:/home/site/wwwroot" cd /home/site/wwwroot && npm start`, which runs npm from `/` and fails with `ENOENT ... open '/package.json'` — the **same error symptom as an empty wwwroot**, so check both. Reset with `az webapp config set --startup-file "npm start"`.
- **Symptom `ENOENT open '/package.json'` has two causes.** Either (a) the build never landed in wwwroot (deploy failed / placeholder `hostingstart.html` only — check `/api/deployments/latest` status and list `/api/vfs/site/wwwroot/`), or (b) a bad startup command with a stray `cd` (above). A healthy `wwwroot` after an Oryx build contains `package.json`, `.next/`, `oryx-manifest.toml`, and `node_modules.tar.gz` (Oryx compresses node_modules and extracts it on first boot).
- **VS Code right-click deploy → empty wwwroot.** Files never reached `/home/site/wwwroot` (only `hostingstart.html` was there). Always use `az webapp deploy --type zip`.
- **`Compress-Archive` drops dotfiles.** `.deployment` was missing from the zip, which can disable Oryx auto-detect. The script uses `[System.IO.Compression.ZipFile]::CreateFromDirectory` instead.
- **`NEXT_PUBLIC_API_BASE` must include `https://`.** The value is baked into the client bundle at build time. Missing scheme → relative URL → fetch hits the web app's own origin → 404/CORS.
- **`NODE_ENV=production` + default `npm install` skips devDependencies.** Next.js needs `tailwindcss`, `@tailwindcss/postcss`, `postcss`, `typescript` at build time. Set `NPM_CONFIG_PRODUCTION=false` so Oryx installs them.
- **`WEBSITE_RUN_FROM_PACKAGE` is incompatible with Oryx build.** If a previous deploy set it, delete it before redeploying.
- **`NEXT_PUBLIC_*` is build-time only.** Changing it after the build won't take effect — you must rebuild and redeploy.
- **API `CORS_ORIGINS` must include the web origin.** See `apps/api-py/Deploy.md`.
- **Don't zip `node_modules` or `.next`** when using Oryx; let it build on the server.
