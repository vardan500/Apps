<#
.SYNOPSIS
  Deploys apps/web (Next.js) to Azure App Service Linux (Node 24) with Oryx build.

.DESCRIPTION
  Encodes every lesson learned during the initial deploy:
    * Sets SCM_DO_BUILD_DURING_DEPLOYMENT=true so Oryx runs npm install + next build on the server
    * Sets NPM_CONFIG_PRODUCTION=false so devDependencies (tailwindcss, postcss, typescript)
      are installed for the build, even though NODE_ENV=production at runtime
    * Sets NEXT_PUBLIC_API_BASE with the required https:// scheme (baked into client bundle)
    * Removes WEBSITE_RUN_FROM_PACKAGE if present (incompatible with Oryx build)
    * Ensures startup command is exactly "npm start" (NOT "cd /home/site/wwwroot && npm start" --
      Azure already cd's into wwwroot; the cd prefix yields a malformed command that runs npm
      from / and fails with ENOENT open '/package.json') and runtime is NODE:24-lts
    * Updates the API's CORS_ORIGINS to include the web origin (and keeps localhost:3000) and
      ensures FastAPI owns CORS (USE_APP_SERVICE_CORS=false, App Service platform CORS cleared) --
      prod authenticates via MSAL + in-process JWT validation, NOT App Service Easy Auth, so there
      is no Return401 layer in front and the FastAPI CORSMiddleware answers the preflight directly
    * Cleans node_modules/.next, zips with [System.IO.Compression.ZipFile] so dotfiles
      (.deployment) are preserved -- PowerShell's Compress-Archive silently skips them
    * Deploys via 'az webapp deploy --type zip --async true' (NOT VS Code right-click, which
      previously left wwwroot empty save for hostingstart.html), then polls the Kudu
      deployment status -- a synchronous deploy can return 504 GatewayTimeout on a ~4 min
      Oryx build even though the build succeeds, so the CLI exit code can't be trusted
    * Tails logs briefly and probes the public URL for HTTP 200

.PARAMETER ResourceGroup
  Resource group containing the web and API App Services.

.PARAMETER WebApp
  Name of the web App Service.

.PARAMETER ApiApp
  Name of the API App Service (for CORS configuration).

.PARAMETER ApiBaseUrl
  Public https URL of the API. Defaults to https://<ApiApp>.azurewebsites.net based on the
  default Azure hostname; override if you have a custom domain or non-default region suffix.

.PARAMETER SkipApiCors
  Skip all API CORS configuration: the CORS_ORIGINS merge, the USE_APP_SERVICE_CORS=false
  assertion, and the App Service platform-CORS clear (use if the API is in another subscription
  or you manage CORS elsewhere). deploy-all.ps1 passes this because it sets CORS itself.

.PARAMETER TailSeconds
  Seconds to tail logs after deploy. 0 = don't tail.

.EXAMPLE
  ./deploy.ps1 -ResourceGroup rg-ai-poc `
               -WebApp wa-aiconcierge-web `
               -ApiApp wa-aiconcierge-api `
               -ApiBaseUrl https://wa-aiconcierge-api-d9frgagmaheggvee.eastus2-01.azurewebsites.net
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [Parameter(Mandatory)] [string] $WebApp,
    [Parameter(Mandatory)] [string] $ApiApp,
    [Parameter(Mandatory)] [string] $ApiBaseUrl,
    [string[]]                       $ExtraCorsOrigins = @("http://localhost:3000"),
    [switch]                         $SkipApiCors,
    [ValidateSet("dev","easyauth")] [string] $AuthMode = "easyauth",
    [int]                            $TailSeconds = 60
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

function Section($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Info($msg)    { Write-Host "  $msg" -ForegroundColor Gray }

# --- Preflight -------------------------------------------------------------
Section "Preflight"
if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw "Azure CLI ('az') not found on PATH."
}
if (-not (Test-Path .\package.json)) {
    throw "package.json not found in $scriptDir. Run this from apps/web."
}
$account = az account show -o json | ConvertFrom-Json
Info "Subscription: $($account.name) ($($account.id))"
Info "Web app:      $WebApp"
Info "API app:      $ApiApp"
Info "API base URL: $ApiBaseUrl"

if ($ApiBaseUrl -notmatch '^https?://') {
    throw "ApiBaseUrl must include the scheme (https://...). Got: $ApiBaseUrl"
}

# --- Web app settings ------------------------------------------------------
Section "Configuring web app settings"
az webapp config appsettings set -g $ResourceGroup -n $WebApp --settings `
    SCM_DO_BUILD_DURING_DEPLOYMENT=true `
    NPM_CONFIG_PRODUCTION=false `
    NODE_ENV=production `
    NEXT_PUBLIC_API_BASE=$ApiBaseUrl `
    NEXT_PUBLIC_AUTH_MODE=$AuthMode `
    -o none
Info "Auth mode: $AuthMode (set NEXT_PUBLIC_AUTH_MODE; Easy Auth must be enabled on the App Service separately -- see DEPLOY.md)"

# Remove Run-From-Package if it was set (e.g., by a prior VS Code deploy) -- it bypasses
# Oryx build and conflicts with the zip-deploy + build-on-server flow.
$rfp = az webapp config appsettings list -g $ResourceGroup -n $WebApp `
    --query "[?name=='WEBSITE_RUN_FROM_PACKAGE'].value | [0]" -o tsv
if ($rfp) {
    Info "Removing stale WEBSITE_RUN_FROM_PACKAGE=$rfp"
    az webapp config appsettings delete -g $ResourceGroup -n $WebApp `
        --setting-names WEBSITE_RUN_FROM_PACKAGE -o none
}

Info "Setting startup command and runtime"
# Startup command MUST be exactly "npm start". Azure's generated /opt/startup/startup.sh
# already does `cd /home/site/wwwroot` before invoking it, so do NOT prefix it with
# `cd /home/site/wwwroot && ...`. Doing so produces the malformed wrapped line
#   PATH="$PATH:/home/site/wwwroot" cd /home/site/wwwroot && npm start
# which runs npm from / and fails with: ENOENT ... open '/package.json'.
az webapp config set -g $ResourceGroup -n $WebApp --startup-file "npm start" -o none
#az webapp config set -g $ResourceGroup -n $WebApp --linux-fx-version "NODE|24-lts" -o none

# --- API CORS --------------------------------------------------------------
if (-not $SkipApiCors) {
    Section "Updating API CORS_ORIGINS"
    $webOrigin = (az webapp show -g $ResourceGroup -n $WebApp --query defaultHostName -o tsv)
    $webUrl    = "https://$webOrigin"

    $existing = az webapp config appsettings list -g $ResourceGroup -n $ApiApp `
        --query "[?name=='CORS_ORIGINS'].value | [0]" -o tsv
    $origins = @()
    if ($existing) { $origins += ($existing -split ',' | ForEach-Object { $_.Trim() }) }
    $origins += $webUrl
    $origins += $ExtraCorsOrigins
    $origins = $origins | Where-Object { $_ } | Select-Object -Unique
    $corsValue = ($origins -join ',')

    Info "CORS_ORIGINS = $corsValue  (FastAPI middleware owns CORS)"
    az webapp config appsettings set -g $ResourceGroup -n $ApiApp `
        --settings CORS_ORIGINS=$corsValue -o none

    # FastAPI owns CORS. Prod authenticates via MSAL + in-process JWT validation
    # (AUTH_JWT_ENABLED), NOT App Service Easy Auth, so there is no Return401 layer
    # in front of the API -- the FastAPI CORSMiddleware answers the OPTIONS preflight
    # directly. USE_APP_SERVICE_CORS must therefore be false, and the App Service
    # platform CORS layer must stay empty (otherwise it disables the middleware and/or
    # emits duplicate Access-Control-Allow-* headers). Assert both here so a standalone
    # web deploy self-heals an app left in the legacy USE_APP_SERVICE_CORS=true state.
    Info "Ensuring FastAPI owns CORS (USE_APP_SERVICE_CORS=false) on $ApiApp"
    az webapp config appsettings set -g $ResourceGroup -n $ApiApp `
        --settings USE_APP_SERVICE_CORS=false -o none
    $existingPlatform = az webapp cors show -g $ResourceGroup -n $ApiApp --query "allowedOrigins" -o tsv
    if ($existingPlatform) {
        $platformList = ($existingPlatform -split "`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if ($platformList.Count -gt 0) {
            az webapp cors remove -g $ResourceGroup -n $ApiApp --allowed-origins @platformList -o none
            Info "Cleared stale App Service CORS origins"
        }
    }
} else {
    Info "Skipping API CORS update (--SkipApiCors)"
}

# --- Build deployment zip --------------------------------------------------
Section "Building deployment zip"
Info "Cleaning node_modules and .next"
Remove-Item -Recurse -Force .\node_modules, .\.next -ErrorAction SilentlyContinue

$zip = Join-Path $env:TEMP "web-deploy-$WebApp.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }

# Use .NET ZipFile.CreateFromDirectory: Compress-Archive silently drops dotfiles
# such as .deployment, which Oryx needs.
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($scriptDir, $zip)

$archive = [System.IO.Compression.ZipFile]::OpenRead($zip)
$hasPkg        = [bool]($archive.Entries | Where-Object { $_.FullName -eq 'package.json' })
$hasDeployment = [bool]($archive.Entries | Where-Object { $_.FullName -eq '.deployment' })
$entryCount    = $archive.Entries.Count
$archive.Dispose()

if (-not $hasPkg)        { throw "package.json missing from zip root -- aborting." }
if (-not $hasDeployment) { Write-Warning ".deployment missing from zip root -- Oryx build may not trigger." }
Info ("Zip: {0}  ({1:N1} KB, {2} entries)" -f $zip, ((Get-Item $zip).Length / 1KB), $entryCount)

# --- Deploy ----------------------------------------------------------------
Section "Deploying to App Service"
Info "Running 'az webapp deploy' -- Oryx will install deps and run 'next build' on the server"

# IMPORTANT: a synchronous 'az webapp deploy' waits for Oryx to finish and can return
# 504 GatewayTimeout on longer builds (this app's server build is ~4 min) EVEN THOUGH the
# build then SUCCEEDS. Don't trust the CLI exit code here -- push with --async and poll the
# Kudu deployment status for the real terminal result (3 = Failed, 4 = Success).
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
az webapp deploy -g $ResourceGroup -n $WebApp --src-path $zip --type zip --async true -o none 2>&1 | Out-Host
$ErrorActionPreference = $prevEAP

Info "Polling Kudu for the real deployment status (the CLI may have already timed out)..."
$cred = az webapp deployment list-publishing-credentials -g $ResourceGroup -n $WebApp -o json | ConvertFrom-Json
$auth = "Basic " + [Convert]::ToBase64String(
    [Text.Encoding]::ASCII.GetBytes("$($cred.publishingUserName):$($cred.publishingPassword)"))
$latestUrl = "https://$WebApp.scm.azurewebsites.net/api/deployments/latest"
$deployStatus = $null
for ($i = 1; $i -le 60; $i++) {
    Start-Sleep -Seconds 10
    try {
        $d = Invoke-RestMethod -Uri $latestUrl -Headers @{ Authorization = $auth } -TimeoutSec 30
    } catch {
        Info "Poll $i -> $($_.Exception.Message), retrying..."
        continue
    }
    Info ("Poll {0} -> status={1} ({2})" -f $i, $d.status, ($d.status_text -replace '\s+', ' '))
    if ($d.status -eq 4) { $deployStatus = "success"; break }
    if ($d.status -eq 3) { $deployStatus = "failed";  break }
}
if ($deployStatus -eq "failed") {
    throw "Oryx build FAILED on the server. Inspect: $latestUrl/log " +
          "(or 'az webapp log deployment show -g $ResourceGroup -n $WebApp')."
} elseif ($deployStatus -ne "success") {
    Write-Warning "Deployment did not reach a terminal status within the poll window. Check $latestUrl"
} else {
    Info "Oryx build succeeded on the server."
}

# --- Verify ----------------------------------------------------------------
Section "Verifying"
$hostName = az webapp show -g $ResourceGroup -n $WebApp --query defaultHostName -o tsv
$url = "https://$hostName"
Info "Public URL: $url"

if ($TailSeconds -gt 0) {
    Info "Tailing logs for $TailSeconds seconds (Ctrl+C to skip)..."
    $job = Start-Job -ScriptBlock {
        param($rg, $app) az webapp log tail -g $rg -n $app
    } -ArgumentList $ResourceGroup, $WebApp
    Start-Sleep -Seconds $TailSeconds
    Stop-Job  $job -ErrorAction SilentlyContinue
    Receive-Job $job -ErrorAction SilentlyContinue | Select-Object -Last 80
    Remove-Job $job -Force -ErrorAction SilentlyContinue
}

Info "Probing $url ..."
$ok = $false
for ($i = 1; $i -le 10; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 15
        if ($resp.StatusCode -eq 200) {
            Write-Host "  HTTP 200 OK on attempt $i" -ForegroundColor Green
            $ok = $true
            break
        } else {
            Info "Attempt $i -> HTTP $($resp.StatusCode), retrying..."
        }
    } catch {
        Info "Attempt $i -> $($_.Exception.Message), retrying in 10s..."
        Start-Sleep -Seconds 10
    }
}

if (-not $ok) {
    Write-Warning "Site did not return 200 within the probe window. Run: az webapp log tail -g $ResourceGroup -n $WebApp"
    exit 1
}

Write-Host "`nDeployment complete: $url" -ForegroundColor Green
