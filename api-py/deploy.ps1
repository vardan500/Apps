<#
.SYNOPSIS
  Deploys apps/api-py (FastAPI) to Azure App Service Linux (Python 3.12) with Oryx build.

.DESCRIPTION
  Encodes the lessons from Deploy.md:
    * Sets SCM_DO_BUILD_DURING_DEPLOYMENT=true so Oryx installs requirements.txt
      into the antenv venv on the server
    * Ensures runtime is PYTHON|3.12 and HTTPS-only is on
    * Sets the gunicorn + uvicorn worker startup command (App Service doesn't
      auto-detect this for FastAPI)
    * Removes WEBSITE_RUN_FROM_PACKAGE if present (incompatible with Oryx build)
    * Stages a clean copy and excludes .env, data/ (local SQLite) and caches
      before zipping; aborts if .env still slips in (secrets belong in App
      Service settings / Key Vault, prod uses managed identity)
    * Vendors the sibling guardrail-workflow package into vendor/ and rewrites
      the requirements editable path so Oryx can install it (the monorepo-
      relative '-e ../agents/guardrail-workflow' path doesn't exist in wwwroot)
    * Zips with [System.IO.Compression.ZipFile] so dotfiles (.deployment) are
      preserved -- PowerShell's Compress-Archive silently skips them
    * Deploys via 'az webapp deploy --type zip'
    * Tails logs briefly and probes /healthz for HTTP 200 (first boot can take
      up to ~15 minutes while Oryx compiles wheels)

.PARAMETER ResourceGroup
  Resource group containing the API App Service.

.PARAMETER ApiApp
  Name of the API App Service.

.PARAMETER ExtraCorsOrigins
  Additional origins to merge into CORS_ORIGINS (existing value is preserved).
  Defaults to http://localhost:3000 for local dev.

.PARAMETER SkipCors
  Skip all CORS configuration: the CORS_ORIGINS merge and the App Service
  platform-CORS clear. USE_APP_SERVICE_CORS=false is still asserted in the base
  app settings regardless. Use when CORS is managed by the web deploy script
  (apps/web/deploy.ps1) or set out-of-band.

.PARAMETER SkipStartupCommand
  Skip (re)setting the startup command. Use if you've customized it on the portal.

.PARAMETER TailSeconds
  Seconds to tail logs after deploy. 0 = don't tail.

.PARAMETER HealthProbeAttempts
  Number of times to poll /healthz before giving up. Oryx first boot can be slow,
  so default is generous.

.EXAMPLE
  ./deploy.ps1 -ResourceGroup rg-ai-poc -ApiApp wa-aiconcierge-api

.EXAMPLE
  ./deploy.ps1 -ResourceGroup rg-ai-poc -ApiApp wa-aiconcierge-api `
               -ExtraCorsOrigins "https://wa-aiconcierge-web.azurewebsites.net","http://localhost:3000"
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [Parameter(Mandatory)] [string] $ApiApp,
    [string[]]                       $ExtraCorsOrigins = @("http://localhost:3000"),
    [switch]                         $SkipCors,
    [switch]                         $SkipStartupCommand,
    [int]                            $TailSeconds = 60,
    [int]                            $HealthProbeAttempts = 30
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

function Section($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Info($msg)    { Write-Host "  $msg" -ForegroundColor Gray }

$StartupCommand = "gunicorn --bind=0.0.0.0:8000 --timeout 600 --workers 2 -k uvicorn.workers.UvicornWorker main:app"

# --- Preflight -------------------------------------------------------------
Section "Preflight"
if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw "Azure CLI ('az') not found on PATH."
}
if (-not (Test-Path .\requirements.txt)) {
    throw "requirements.txt not found in $scriptDir. Run this from apps/api-py."
}
if (-not (Test-Path .\main.py)) {
    throw "main.py not found in $scriptDir. Run this from apps/api-py."
}
$account = az account show -o json | ConvertFrom-Json
Info "Subscription:    $($account.name) ($($account.id))"
Info "Resource group:  $ResourceGroup"
Info "API app:         $ApiApp"

# --- App settings ----------------------------------------------------------
Section "Configuring API app settings"
# USE_APP_SERVICE_CORS=false: FastAPI owns CORS via its CORSMiddleware. Prod
# authenticates with MSAL + in-process JWT validation (AUTH_JWT_ENABLED), not
# App Service Easy Auth, so nothing intercepts the OPTIONS preflight before
# FastAPI -- the middleware must stay enabled. Asserted on every deploy so an
# app stuck in the legacy USE_APP_SERVICE_CORS=true state self-heals.
az webapp config appsettings set -g $ResourceGroup -n $ApiApp --settings `
    SCM_DO_BUILD_DURING_DEPLOYMENT=true `
    USE_APP_SERVICE_CORS=false `
    -o none

# Remove Run-From-Package if it was set (e.g., by a prior VS Code deploy) --
# it bypasses Oryx build and conflicts with the zip-deploy + build-on-server flow.
$rfp = az webapp config appsettings list -g $ResourceGroup -n $ApiApp `
    --query "[?name=='WEBSITE_RUN_FROM_PACKAGE'].value | [0]" -o tsv
if ($rfp) {
    Info "Removing stale WEBSITE_RUN_FROM_PACKAGE=$rfp"
    az webapp config appsettings delete -g $ResourceGroup -n $ApiApp `
        --setting-names WEBSITE_RUN_FROM_PACKAGE -o none
}

if (-not $SkipCors) {
    Section "Merging CORS_ORIGINS"
    $existing = az webapp config appsettings list -g $ResourceGroup -n $ApiApp `
        --query "[?name=='CORS_ORIGINS'].value | [0]" -o tsv
    $origins = @()
    if ($existing) { $origins += ($existing -split ',' | ForEach-Object { $_.Trim() }) }
    $origins += $ExtraCorsOrigins
    $origins = $origins | Where-Object { $_ } | Select-Object -Unique
    $corsValue = ($origins -join ',')
    Info "CORS_ORIGINS = $corsValue"
    az webapp config appsettings set -g $ResourceGroup -n $ApiApp `
        --settings CORS_ORIGINS=$corsValue -o none

    # FastAPI owns CORS (USE_APP_SERVICE_CORS=false, set above). The App Service
    # platform CORS layer must stay empty -- if populated it disables the
    # middleware and/or emits duplicate Access-Control-Allow-* headers. Clear any
    # stale origins so a standalone API deploy self-heals.
    $existingPlatform = az webapp cors show -g $ResourceGroup -n $ApiApp --query "allowedOrigins" -o tsv
    if ($existingPlatform) {
        $platformList = ($existingPlatform -split "`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if ($platformList.Count -gt 0) {
            az webapp cors remove -g $ResourceGroup -n $ApiApp --allowed-origins @platformList -o none
            Info "Cleared stale App Service CORS origins"
        }
    }
} else {
    Info "Skipping CORS update (--SkipCors)"
}

# --- Runtime + startup command --------------------------------------------
Section "Configuring runtime and startup command"
az webapp config set -g $ResourceGroup -n $ApiApp --linux-fx-version "PYTHON|3.12" -o none
az webapp update -g $ResourceGroup -n $ApiApp --https-only true -o none

if (-not $SkipStartupCommand) {
    Info "Startup: $StartupCommand"
    az webapp config set -g $ResourceGroup -n $ApiApp --startup-file $StartupCommand -o none
} else {
    Info "Skipping startup command update (--SkipStartupCommand)"
}

# --- Build deployment zip --------------------------------------------------
Section "Building deployment zip"
Info "Cleaning .venv, __pycache__, logs"
Remove-Item -Recurse -Force .\.venv, .\__pycache__, .\logs -ErrorAction SilentlyContinue
Get-ChildItem -Path . -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# Stage the deployable tree in a temp dir so local-only / secret files never
# ship: .env holds live keys (prod uses managed identity / Key Vault), data/ is
# the local SQLite db (prod uses Postgres), and the caches are server-rebuilt.
$staging = Join-Path $env:TEMP "api-stage-$ApiApp"
if (Test-Path $staging) { Remove-Item $staging -Recurse -Force }
New-Item -ItemType Directory -Path $staging | Out-Null

$excludeNames = @('.env', '.venv', 'data', 'logs',
                  '.pytest_cache', '.mypy_cache', '.ruff_cache', '__pycache__')
Get-ChildItem -Path $scriptDir -Force |
    Where-Object { $excludeNames -notcontains $_.Name } |
    ForEach-Object { Copy-Item $_.FullName -Destination $staging -Recurse -Force }
# Strip any nested caches the recursive copy pulled in.
Get-ChildItem -Path $staging -Recurse -Force -Directory -ErrorAction SilentlyContinue |
    Where-Object { $excludeNames -contains $_.Name } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# --- Vendor the in-process guardrail-workflow package ----------------------
# requirements.txt installs it via a relative editable path
# (-e ../agents/guardrail-workflow) that only exists in the monorepo checkout.
# Oryx builds from the deployed zip (wwwroot) alone, so copy the package into
# the zip under vendor/ and rewrite the requirements line to install it there.
Section "Vendoring guardrail-workflow package"
$pkgSrc = Join-Path $scriptDir "..\agents\guardrail-workflow"
if (-not (Test-Path (Join-Path $pkgSrc "pyproject.toml"))) {
    throw "guardrail-workflow package not found at ../agents/guardrail-workflow (required by requirements.txt)."
}
$vendorDir = Join-Path $staging "vendor\guardrail-workflow"
New-Item -ItemType Directory -Path $vendorDir -Force | Out-Null
# Only the installable bits — the guardrail_workflow package + pyproject (+README).
# hosted/ and tests/ aren't needed for the in-process (Runtime A) install.
Copy-Item (Join-Path $pkgSrc "pyproject.toml") -Destination $vendorDir -Force
Copy-Item (Join-Path $pkgSrc "README.md") -Destination $vendorDir -Force -ErrorAction SilentlyContinue
Copy-Item (Join-Path $pkgSrc "guardrail_workflow") -Destination $vendorDir -Recurse -Force
Get-ChildItem -Path $vendorDir -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Info "Vendored guardrail_workflow -> vendor/guardrail-workflow"

# Rewrite the editable monorepo path to the vendored path in the STAGED
# requirements.txt only (the source file under version control is untouched).
$stagedReq = Join-Path $staging "requirements.txt"
# Match just the "-e ../agents/guardrail-workflow" token (no trailing anchor) so
# it's CRLF-safe and preserves the line ending; replace only that span.
$reqRaw = Get-Content $stagedReq -Raw
$reqPattern = '(?m)^[ \t]*-e[ \t]+\.\./agents/guardrail-workflow'
if ($reqRaw -match $reqPattern) {
    $reqRaw = [regex]::Replace($reqRaw, $reqPattern, './vendor/guardrail-workflow')
    Set-Content -Path $stagedReq -Value $reqRaw -Encoding UTF8 -NoNewline
    Info "Rewrote requirements.txt: -e ../agents/guardrail-workflow -> ./vendor/guardrail-workflow"
} else {
    Write-Warning "Did not find '-e ../agents/guardrail-workflow' in requirements.txt to rewrite -- the vendored package may not be installed on the server."
}

$zip = Join-Path $env:TEMP "api-deploy-$ApiApp.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }

# Use .NET ZipFile.CreateFromDirectory: Compress-Archive silently drops dotfiles
# such as .deployment, which Oryx needs.
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($staging, $zip)
Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue

$archive = [System.IO.Compression.ZipFile]::OpenRead($zip)
$entryNames    = $archive.Entries | ForEach-Object { $_.FullName }
$hasReqs       = $entryNames -contains 'requirements.txt'
$hasMain       = $entryNames -contains 'main.py'
$hasDeployment = $entryNames -contains '.deployment'
$hasEnv        = $entryNames -contains '.env'
$hasVenv       = [bool]($entryNames | Where-Object { $_ -like '.venv/*' })
$hasVendorProj = $entryNames -contains 'vendor/guardrail-workflow/pyproject.toml'
$hasVendorPkg  = $entryNames -contains 'vendor/guardrail-workflow/guardrail_workflow/__init__.py'
$entryCount    = $archive.Entries.Count
$archive.Dispose()

if (-not $hasReqs)       { throw "requirements.txt missing from zip root -- aborting." }
if (-not $hasMain)       { throw "main.py missing from zip root -- aborting." }
if (-not $hasDeployment) { Write-Warning ".deployment missing from zip root -- Oryx build may not trigger." }
if ($hasEnv)             { throw ".env was included in the zip; aborting (secrets must live in App Service settings / Key Vault, not source)." }
if ($hasVenv)            { throw ".venv was included in the zip; aborting (server arch/python won't match)." }
if (-not $hasVendorProj -or -not $hasVendorPkg) {
    throw "vendored guardrail-workflow package missing from zip (expected vendor/guardrail-workflow) -- Oryx would fail to install requirements.txt. Aborting."
}
Info ("Zip: {0}  ({1:N1} KB, {2} entries)" -f $zip, ((Get-Item $zip).Length / 1KB), $entryCount)

# --- Deploy ----------------------------------------------------------------
Section "Deploying to App Service"
Info "Running 'az webapp deploy' -- Oryx will build antenv and install requirements.txt on the server"
az webapp deploy -g $ResourceGroup -n $ApiApp --src-path $zip --type zip -o table

Info "Restarting app"
az webapp restart -g $ResourceGroup -n $ApiApp -o none

# --- Verify ----------------------------------------------------------------
Section "Verifying"
$hostName = az webapp show -g $ResourceGroup -n $ApiApp --query defaultHostName -o tsv
$url      = "https://$hostName"
$health   = "$url/healthz"
Info "Public URL:    $url"
Info "Health probe:  $health"

if ($TailSeconds -gt 0) {
    Info "Tailing logs for $TailSeconds seconds (Ctrl+C to skip)..."
    $job = Start-Job -ScriptBlock {
        param($rg, $app) az webapp log tail -g $rg -n $app
    } -ArgumentList $ResourceGroup, $ApiApp
    Start-Sleep -Seconds $TailSeconds
    Stop-Job  $job -ErrorAction SilentlyContinue
    Receive-Job $job -ErrorAction SilentlyContinue | Select-Object -Last 120
    Remove-Job $job -Force -ErrorAction SilentlyContinue
}

Info "Probing $health (Oryx first boot can take up to ~15 min)..."
$ok = $false
for ($i = 1; $i -le $HealthProbeAttempts; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri $health -UseBasicParsing -TimeoutSec 20
        if ($resp.StatusCode -eq 200) {
            Write-Host "  HTTP 200 OK on attempt $i" -ForegroundColor Green
            $ok = $true
            break
        } else {
            Info "Attempt $i -> HTTP $($resp.StatusCode), retrying in 20s..."
        }
    } catch {
        Info "Attempt $i -> $($_.Exception.Message), retrying in 20s..."
    }
    Start-Sleep -Seconds 20
}

if (-not $ok) {
    Write-Warning "Health endpoint did not return 200 within the probe window."
    Write-Warning "Tail logs with: az webapp log tail -g $ResourceGroup -n $ApiApp"
    exit 1
}

Write-Host "`nDeployment complete: $url" -ForegroundColor Green
