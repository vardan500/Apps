<#
================================================================================
  AI Concierge — full Azure deployment (MSAL + fastapi-azure-auth)
================================================================================
  Deploys the FastAPI API + Next.js web to Azure App Service, creates an Entra
  app registration for browser sign-in (MSAL) and in-API JWT validation
  (fastapi-azure-auth), wires Log Analytics + App Insights, runs the DB
  migration, and verifies the result.

  HOW TO USE
    1. az login ; az account set --subscription "<your-sub-id>"
    2. Edit the CONFIG block below (resource group, region, unique prefix,
       and your existing Foundry / Postgres / Content Safety details).
    3. Run the whole file:   ./apps/deploy-all.ps1
       ...or paste it REGION BY REGION (VS Code: select a #region, F8/Run Selection).
       Every region prints a banner and is safe to re-run.

  REUSES (you must already have):
    * Foundry resource + models (and, for the default control plane, a Foundry
      project — set $FoundryProjectEndpoint).
    * PostgreSQL Flexible Server with:
        - TLS on
        - "PostgreSQL and Microsoft Entra authentication" enabled
        - The runner's `az` user added as **Microsoft Entra Admin** on the
          server (region 07b connects as that user to create the API MI's
          Postgres role and grant DML privileges).
        - The target database `$PgDatabase` already created.
    * Optionally Content Safety / Language.

  See DEPLOYMENT.md for the full write-up, the identity model, and gotchas.

  IMPORTANT: Make sure PIM role has been activated for user registration - Application Administrator
  IMPORTANT: The user running `az login` must be the Postgres server's Microsoft
             Entra admin. Without that, region 07b (MI role + grants) will fail.
================================================================================
#>

#requires -Version 7.0
$ErrorActionPreference = "Stop"

# ============================================================================
#  CONFIG  —  EDIT THIS BLOCK
# ============================================================================

# --- Core placement ---------------------------------------------------------
$ResourceGroup = "rg-aiconcierge"           # created if missing
$Location      = "centralus"                # any region with App Service + your AI resources
$NamePrefix    = "aiconcierge"              # used to build resource names
$Suffix        = ([guid]::NewGuid().ToString("N").Substring(0,6))  # global-uniqueness suffix; pin it to re-run against the same apps
$PlanSku       = "B2"                       # App Service Plan tier (B2 = 2 vCPU / 3.5 GB)
$ApiRuntime    = "PYTHON:3.12"
$WebRuntime    = "NODE:24-lts"              # fall back to NODE:22-lts if 24 isn't offered in your region

# --- Where the source lives (folder containing api-py/ and web/) ------------
$AppsRoot = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }

# --- Entra app registration -------------------------------------------------
$AppDisplayName  = "AI Concierge"
$SignInAudience  = "AzureADMyOrg"           # single tenant. Use AzureADMultipleOrgs for multi-tenant.
$ScopeName       = "user_impersonation"     # exposed delegated scope the SPA requests
$TenantId        = (az account show --query tenantId -o tsv)

# --- Microsoft Foundry control plane (REUSED — supply your own) -------------
# Model calls go through a service-managed Foundry agent per deployed model
# (Microsoft Agent Framework, async). Keyless — the API web app's managed identity
# needs the "Azure AI User" role on the Foundry account (granted below). The app
# fails to start without $FoundryProjectEndpoint. Provision one agent per model
# first (their instructions come from the system prompt):
#   python scripts/provision_foundry_agents.py
$FoundryProjectEndpoint = ""                 # REQUIRED: https://<resource>.services.ai.azure.com/api/projects/<project>
# Approved model catalog (JSON array). deploymentName matches your Foundry model
# deployment; agentName matches the provisioned Foundry agent.
$FoundryModelsJson = '[{"id":"gpt-4.1","displayName":"GPT-4.1","deploymentName":"gpt-4.1","agentName":"tcai-gpt-4.1"}]'
# Foundry resource (RG + account name) so the deploy script can grant the API web
# app's managed identity the control-plane role on the Foundry account. Leave
# $FoundryAccountName = "" to skip the role assignment.
$FoundryResourceGroup = $ResourceGroup
$FoundryAccountName   = "<your-foundry>"

# --- Content Safety / Language (OPTIONAL — leave endpoints "" to skip) -------
$ContentSafetyEndpoint = ""                 # e.g. https://<res>.cognitiveservices.azure.com/
$ContentSafetyApiKey   = ""
$ContentSafetyResourceGroup = $ResourceGroup
$ContentSafetyAccountName   = ""             # set to enable MI role assignment
$LanguageEndpoint      = ""
$LanguageApiKey        = ""
$LanguageResourceGroup = $ResourceGroup
$LanguageAccountName   = ""                  # set to enable MI role assignment

# --- PostgreSQL (REUSED) ----------------------------------------------------
# Full SQLAlchemy async URL. For mixed auth a password in the URL is the
# fallback used when the API web app's managed identity can't get a token.
# The **user segment** of the URL doubles as the AAD principal name when the
# password is dropped — keep it equal to the API web app name
# ("wa-$NamePrefix-$Suffix") so the role created in region 07b matches.
$DatabaseUrl     = "postgresql+asyncpg://<pguser>:<pgpassword>@<server>.postgres.database.azure.com:5432/<db>"
$PgServerName    = "<server>"               # Flexible Server name (for firewall rules + psql host)
$PgResourceGroup = $ResourceGroup           # RG of the Postgres server (often different)
$PgDatabase      = "postgres"               # Database the API connects to; must already exist and match the DB in $DatabaseUrl
# Optional override. Leave "" to use the currently logged-in `az` user (must be
# the server's Microsoft Entra admin). Set explicitly only when the deploy
# runner's `az` context is different from the Postgres Entra admin.
$PgEntraAdminUpn = ""

# --- Attachment blob storage ------------------------------------------------
# Session-scoped attachments are persisted in a CMK-friendly Storage account.
# Account name: lowercase alphanumeric, 3-24 chars, globally unique.
$StorageAccountName  = "st$NamePrefix$Suffix"
$AttachmentContainer = "tcai-attachments"

# --- Optional end-to-end token test (no browser needed) ---------------------
$CreateTestUser  = $true                    # create a native member tester@<tenant>.onmicrosoft.com
$RunTokenTest    = $true                    # ROPC token -> call the live API -> expect 200

# ============================================================================
#  DERIVED NAMES + HELPERS  (run this region before any other)
# ============================================================================
#region 00 - setup
function Banner($m) { Write-Host "`n=== $m ===" -ForegroundColor Cyan }
function Info($m)   { Write-Host "  $m" -ForegroundColor Gray }

$PlanName = "asp-$NamePrefix-$Suffix"
$ApiApp   = "wa-$NamePrefix-api-$Suffix"
$WebApp   = "wa-$NamePrefix-web-$Suffix"
$LawName  = "law-$NamePrefix-$Suffix"
$AppiName = "appi-$NamePrefix-$Suffix"

Banner "Config"
Info "Subscription : $(az account show --query name -o tsv)"
Info "Tenant       : $TenantId"
Info "ResourceGroup: $ResourceGroup ($Location)"
Info "Plan/API/Web : $PlanName / $ApiApp / $WebApp"
Info "Observability: $LawName / $AppiName"
Info "Storage      : $StorageAccountName / $AttachmentContainer"
Info "Postgres     : $PgServerName / db=$PgDatabase"
Info "Apps source  : $AppsRoot"
if (-not (Test-Path "$AppsRoot/api-py/deploy.ps1")) { throw "api-py/deploy.ps1 not found under $AppsRoot. Set `$AppsRoot to the folder containing api-py/ and web/." }
if (-not (Get-Command psql -ErrorAction SilentlyContinue)) {
    throw "psql not found on PATH. Install the PostgreSQL client (e.g. `winget install PostgreSQL.PostgreSQL.17` or `choco install postgresql`) — region 07b uses it to create the API managed-identity role on the server."
}
# Helper: ensure the App Insights CLI extension is present (quietly).
az extension add -n application-insights -y 2>$null | Out-Null
#endregion

# ============================================================================
#  1. Resource group, App Service Plan (B2), both web apps
# ============================================================================
#region 01 - core infra
Banner "Resource group + plan + apps"
az group create -n $ResourceGroup -l $Location -o none
az appservice plan create -g $ResourceGroup -n $PlanName --is-linux --sku $PlanSku -l $Location -o none
az webapp create -g $ResourceGroup -p $PlanName -n $ApiApp --runtime $ApiRuntime -o none
az webapp create -g $ResourceGroup -p $PlanName -n $WebApp --runtime $WebRuntime -o none
az webapp update -g $ResourceGroup -n $ApiApp --https-only true -o none
az webapp update -g $ResourceGroup -n $WebApp --https-only true -o none
Info "created plan + 2 apps (HTTPS-only)"
#endregion

# ============================================================================
#  2. Managed identity (used for managed-identity access to Foundry/DB if you
#     drop the keys later; harmless to enable now)
# ============================================================================
#region 02 - managed identity
Banner "Managed identity"
az webapp identity assign -g $ResourceGroup -n $ApiApp -o none
az webapp identity assign -g $ResourceGroup -n $WebApp -o none
Info "system-assigned identities enabled"
#endregion

# ============================================================================
#  3. Log Analytics + Application Insights (wired to the API)
# ============================================================================
#region 03 - observability
Banner "Log Analytics + App Insights"
az monitor log-analytics workspace create -g $ResourceGroup -n $LawName -l $Location -o none
$LawId = az monitor log-analytics workspace show -g $ResourceGroup -n $LawName --query id -o tsv
az monitor app-insights component create -g $ResourceGroup -a $AppiName -l $Location `
    --workspace $LawId --kind web --application-type web -o none
$AppiConn = az monitor app-insights component show -g $ResourceGroup -a $AppiName --query connectionString -o tsv
Info "App Insights connection string captured"

# Ship App Service console/HTTP logs + metrics to the workspace (both apps).
foreach ($app in @($ApiApp, $WebApp)) {
    az webapp log config -g $ResourceGroup -n $app --application-logging filesystem --web-server-logging filesystem -o none
    $appId = az webapp show -g $ResourceGroup -n $app --query id -o tsv
    az monitor diagnostic-settings create -n "to-law" --resource $appId --workspace $LawId `
        --logs    '[{\"category\":\"AppServiceConsoleLogs\",\"enabled\":true},{\"category\":\"AppServiceHTTPLogs\",\"enabled\":true}]' `
        --metrics '[{\"category\":\"AllMetrics\",\"enabled\":true}]' -o none 2>$null
}
Info "diagnostic settings -> $LawName"
#endregion

# ============================================================================
#  3b. Storage account + attachment container + RBAC for API managed identity
#      The API's attachment subsystem (services/storage/blob_client.py) uses
#      DefaultAzureCredential against this account when
#      ATTACHMENT_BLOB_ACCOUNT_URL is set (no API key path for Blob).
# ============================================================================
#region 03b - attachment storage
Banner "Attachment storage account + container + RBAC"

# Idempotent: az storage account create is a no-op if the account already
# exists in this RG with the same SKU/kind. Public blob access is disabled;
# long-term hardening (private endpoint, CMK, deny-public-network) is a
# follow-up — out of scope for this script.
az storage account create `
    -g $ResourceGroup -n $StorageAccountName -l $Location `
    --sku Standard_LRS --kind StorageV2 `
    --https-only true --min-tls-version TLS1_2 `
    --allow-blob-public-access false -o none

# Create the container using the deployer's own AAD identity. Requires the
# caller to have Storage Blob Data Contributor (or higher) on the account.
# If your deployer is account-admin only, swap --auth-mode login for
# --auth-mode key and add --account-key from `az storage account keys list`.
az storage container create `
    --name $AttachmentContainer `
    --account-name $StorageAccountName `
    --auth-mode login -o none 2>$null

# Grant the API web app's system-assigned MI data-plane access on the
# container only (least privilege; the script's MI assignment in region 02
# has already enabled the identity).
$ApiPrincipalId = az webapp identity show -g $ResourceGroup -n $ApiApp --query principalId -o tsv
$ContainerScope = "/subscriptions/$(az account show --query id -o tsv)/resourceGroups/$ResourceGroup/providers/Microsoft.Storage/storageAccounts/$StorageAccountName/blobServices/default/containers/$AttachmentContainer"
az role assignment create `
    --role "Storage Blob Data Contributor" `
    --assignee-object-id $ApiPrincipalId `
    --assignee-principal-type ServicePrincipal `
    --scope $ContainerScope -o none 2>$null

$AttachmentBlobAccountUrl = "https://$StorageAccountName.blob.core.windows.net"
Info "storage $StorageAccountName / container $AttachmentContainer ready; MI granted Storage Blob Data Contributor"
#endregion

# ============================================================================
#  3c. Cognitive Services data-plane RBAC for API managed identity
#      Without these, the API falls back to MI auth (when keys are blank) and
#      hits 'PermissionDenied' on Foundry / Language / Content Safety calls.
#      Each block is skipped when the account name is left blank.
# ============================================================================
#region 03c - cognitive services RBAC
Banner "Cognitive Services RBAC for API MI"

# Reuse $ApiPrincipalId if region 03b ran; otherwise look it up.
if (-not $ApiPrincipalId) {
    $ApiPrincipalId = az webapp identity show -g $ResourceGroup -n $ApiApp --query principalId -o tsv
}

function Grant-CogRole($accountRg, $accountName, $roleName, $label) {
    if (-not $accountName) {
        Info "$label : skipped (no account name configured)"
        return
    }
    $scope = az cognitiveservices account show -g $accountRg -n $accountName --query id -o tsv 2>$null
    if (-not $scope) {
        Info "$label : skipped (account $accountName not found in $accountRg)"
        return
    }
    az role assignment create `
        --role $roleName `
        --assignee-object-id $ApiPrincipalId `
        --assignee-principal-type ServicePrincipal `
        --scope $scope -o none 2>$null
    Info "$label : '$roleName' granted on $accountName"
}

# Foundry control plane: the Microsoft Agent Framework calls the Foundry agent
# via AIProjectClient, which needs a project-scoped data action. "Azure AI User"
# on the Foundry account covers it; skipped automatically if the role isn't
# present in the tenant.
Grant-CogRole $FoundryResourceGroup       $FoundryAccountName       "Azure AI User"               "Foundry (control plane)"
# Language: PII analyze.
Grant-CogRole $LanguageResourceGroup      $LanguageAccountName      "Cognitive Services User"     "Language"
# Content Safety: analyze + shield prompt. Uses the generic Cognitive Services User role.
Grant-CogRole $ContentSafetyResourceGroup $ContentSafetyAccountName "Cognitive Services User"     "Content Safety"
#endregion

# ============================================================================
#  4. Entra app registration (SPA client + API resource, one app)
#     - SPA redirect URI (PKCE, no secret)
#     - exposes scope api://<appId>/<ScopeName>
#     - pre-authorizes ITSELF for that scope (no consent prompt)
#     - requestedAccessTokenVersion = 2  (v2 tokens for fastapi-azure-auth)
# ============================================================================
#region 04 - app registration
Banner "Entra app registration"
$WebOrigin = "https://$WebApp.azurewebsites.net"

# Create (or find) the app registration.
$AppId = az ad app list --display-name $AppDisplayName --query "[0].appId" -o tsv
if (-not $AppId) {
    $AppId = az ad app create --display-name $AppDisplayName --sign-in-audience $SignInAudience --query appId -o tsv
    Info "created app registration $AppId"
} else {
    Info "reusing existing app registration $AppId"
}
$AppObjId = az ad app show --id $AppId --query id -o tsv
az ad sp create --id $AppId -o none 2>$null   # ensure a service principal exists

# Application ID URI = api://<appId>  (identifies the API resource)
az ad app update --id $AppId --identifier-uris "api://$AppId" -o none

# SPA redirect URI for MSAL (auth code + PKCE).
# Reuse the existing scope id if the app already exposes $ScopeName — Graph won't
# let you swap the id of an *enabled* scope, so regenerating it would break re-runs.
$existingScopeId = az ad app show --id $AppId --query "api.oauth2PermissionScopes[?value=='$ScopeName'].id | [0]" -o tsv
$ScopeId = if ($existingScopeId) { $existingScopeId } else { [guid]::NewGuid().ToString() }

# Step 1: commit the scope (+ SPA redirect + token version). NO preAuthorizedApplications
# yet — Graph validates delegatedPermissionIds against scopes that ALREADY exist on the
# app, so the scope must be saved before anything can reference it.
$scopeBody = @{
    spa = @{ redirectUris = @($WebOrigin) }
    api = @{
        requestedAccessTokenVersion = 2
        oauth2PermissionScopes = @(@{
            id = $ScopeId; value = $ScopeName; type = "User"; isEnabled = $true
            adminConsentDisplayName = "Access $AppDisplayName"
            adminConsentDescription = "Access the $AppDisplayName API on behalf of the signed-in user."
            userConsentDisplayName  = "Access $AppDisplayName"
            userConsentDescription  = "Access the API on your behalf."
        })
    }
} | ConvertTo-Json -Depth 8
$bodyFile = New-TemporaryFile
$scopeBody | Set-Content -Path $bodyFile -Encoding utf8
az rest --method patch --url "https://graph.microsoft.com/v1.0/applications/$AppObjId" `
    --headers "Content-Type=application/json" --body "@$bodyFile" -o none

# Step 2: now that the scope exists, pre-authorize this app for it (no consent prompt).
$preauthBody = @{
    api = @{ preAuthorizedApplications = @(@{ appId = $AppId; delegatedPermissionIds = @($ScopeId) }) }
} | ConvertTo-Json -Depth 8
$preauthBody | Set-Content -Path $bodyFile -Encoding utf8
az rest --method patch --url "https://graph.microsoft.com/v1.0/applications/$AppObjId" `
    --headers "Content-Type=application/json" --body "@$bodyFile" -o none
Remove-Item $bodyFile -Force
Info "SPA redirect=$WebOrigin ; scope=api://$AppId/$ScopeName ; tokenVersion=2 ; self pre-authorized"
$ApiScope = "api://$AppId/$ScopeName"
#endregion

# ============================================================================
#  5. API app settings  (auth = in-app JWT validation; CORS owned by FastAPI)
# ============================================================================
#region 05 - api settings
Banner "API app settings"
$apiSettings = @(
    @{ name="SCM_DO_BUILD_DURING_DEPLOYMENT"; value="true" }
    @{ name="WEBSITES_PORT";                  value="8000" }
    @{ name="AUTH_JWT_ENABLED";               value="true" }
    @{ name="AUTH_EASY_AUTH_ENABLED";         value="false" }
    @{ name="AUTH_DEV_HEADER_ENABLED";        value="false" }
    @{ name="ENTRA_TENANT_ID";                value=$TenantId }
    @{ name="ENTRA_API_CLIENT_ID";            value=$AppId }
    @{ name="ENTRA_API_SCOPE";                value=$ScopeName }
    @{ name="FOUNDRY_MODELS";                 value=$FoundryModelsJson }
    # Foundry control plane (keyless — the API MI needs the "Azure AI User" role on
    # the project). FOUNDRY_PROJECT_ENDPOINT is required; if left empty here the
    # Where-Object filter below drops it and the API fails to start until it's set.
    @{ name="FOUNDRY_PROJECT_ENDPOINT";       value=$FoundryProjectEndpoint }
    @{ name="DATABASE_URL";                   value=$DatabaseUrl }
    # "entra" = passwordless AAD auth via the API MI (the role is created in
    # region 07b). The DATABASE_URL user segment must equal the API web app name.
    @{ name="DATABASE_AUTH_MODE";             value="entra" }
    @{ name="DATABASE_SSL";                   value="true" }
    @{ name="CORS_ORIGINS";                   value=$WebOrigin }
    @{ name="USE_APP_SERVICE_CORS";           value="false" }
    @{ name="APPLICATIONINSIGHTS_CONNECTION_STRING"; value=$AppiConn }
    @{ name="OTEL_SERVICE_NAME";              value="$NamePrefix-api" }
    # Quiet the chatty Azure SDK / OpenTelemetry exporter loggers (e.g. the
    # per-flush "Transmission succeeded" spam) on the App Service log stream.
    # Does not change what is exported to App Insights. Drop to INFO/DEBUG only
    # when troubleshooting telemetry delivery.
    @{ name="TELEMETRY_LOG_LEVEL";            value="WARNING" }
    # Audit events export to App Insights as `audit_`-prefixed customDimensions
    # on the `traces` table (queryable in KQL). The include flags also gate the
    # prompt/response *text* export; set explicitly rather than relying on code
    # defaults. Set AUDIT_APPINSIGHTS_ENABLED=false to suppress the export.
    @{ name="AUDIT_APPINSIGHTS_ENABLED";      value="true" }
    @{ name="AUDIT_LOG_INCLUDE_PROMPTS";      value="true" }
    @{ name="AUDIT_LOG_INCLUDE_RESPONSES";    value="true" }
    @{ name="CONTENT_SAFETY_ENDPOINT";        value=$ContentSafetyEndpoint }
    @{ name="CONTENT_SAFETY_API_KEY";         value=$ContentSafetyApiKey }
    @{ name="LANGUAGE_ENDPOINT";              value=$LanguageEndpoint }
    @{ name="LANGUAGE_API_KEY";               value=$LanguageApiKey }
    @{ name="ATTACHMENT_BLOB_ACCOUNT_URL";    value=$AttachmentBlobAccountUrl }
    @{ name="ATTACHMENT_BLOB_CONTAINER";      value=$AttachmentContainer }
) | Where-Object { $_.value -ne "" -and $_.value -ne $null }

$apiFile = New-TemporaryFile
$apiSettings | ConvertTo-Json -AsArray | Set-Content -Path $apiFile -Encoding utf8
az webapp config appsettings set -g $ResourceGroup -n $ApiApp --settings "@$apiFile" -o none
Remove-Item $apiFile -Force
# Startup command (App Service does not auto-detect gunicorn for FastAPI).
az webapp config set -g $ResourceGroup -n $ApiApp `
    --startup-file "gunicorn --bind=0.0.0.0:8000 --timeout 600 --workers 2 -k uvicorn.workers.UvicornWorker main:app" -o none
# Make sure no stale App Service CORS competes with FastAPI's CORS.
$existingCors = az webapp cors show -g $ResourceGroup -n $ApiApp --query "allowedOrigins" -o tsv
if ($existingCors) { az webapp cors remove -g $ResourceGroup -n $ApiApp --allowed-origins $existingCors.Split("`n") -o none 2>$null }
Info "API settings + startup set ; App Service CORS cleared"
#endregion

# ============================================================================
#  6. Web app settings  (NEXT_PUBLIC_* are build-time -> baked by Oryx)
# ============================================================================
#region 06 - web settings
Banner "Web app settings"
$webSettings = @(
    @{ name="SCM_DO_BUILD_DURING_DEPLOYMENT"; value="true" }
    @{ name="NPM_CONFIG_PRODUCTION";          value="false" }   # need devDeps (tailwind/ts) at build
    @{ name="NODE_ENV";                       value="production" }
    @{ name="NEXT_PUBLIC_API_BASE";           value="https://$ApiApp.azurewebsites.net" }
    @{ name="NEXT_PUBLIC_AUTH_MODE";          value="easyauth" }  # = Entra via MSAL (not Easy Auth)
    @{ name="NEXT_PUBLIC_ENTRA_CLIENT_ID";    value=$AppId }
    @{ name="NEXT_PUBLIC_ENTRA_TENANT_ID";    value=$TenantId }
    @{ name="NEXT_PUBLIC_ENTRA_API_SCOPE";    value=$ApiScope }
)
$webFile = New-TemporaryFile
$webSettings | ConvertTo-Json -AsArray | Set-Content -Path $webFile -Encoding utf8
az webapp config appsettings set -g $ResourceGroup -n $WebApp --settings "@$webFile" -o none
Remove-Item $webFile -Force
Info "web NEXT_PUBLIC_* settings set"
#endregion

# ============================================================================
#  7. Postgres firewall  (let App Service reach the DB + allow this runner for
#     the migration). "Allow Azure services" is the simplest; a targeted
#     alternative (the API's outbound IPs) is shown in the comment below.
# ============================================================================
#region 07 - postgres firewall
Banner "Postgres firewall"
# Simplest: allow Azure-hosted services (App Service outbound) to connect.
az postgres flexible-server firewall-rule create -g $PgResourceGroup -n $PgServerName `
    --rule-name "AllowAzureServices" --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0 -o none 2>$null
# Targeted alternative (more restrictive) — uncomment to use specific outbound IPs instead:
#   $ips = (az webapp show -g $ResourceGroup -n $ApiApp --query possibleOutboundIpAddresses -o tsv).Split(",")
#   foreach ($ip in $ips) { az postgres flexible-server firewall-rule create -g $PgResourceGroup -n $PgServerName --rule-name ("api-"+$ip.Replace(".","-")) --start-ip-address $ip --end-ip-address $ip -o none 2>$null }

# Allow THIS machine so the migration (next region) can connect.
$myIp = (Invoke-RestMethod -Uri "https://api.ipify.org").Trim()
az postgres flexible-server firewall-rule create -g $PgResourceGroup -n $PgServerName `
    --rule-name "deploy-runner" --start-ip-address $myIp --end-ip-address $myIp -o none 2>$null
Info "firewall: Azure services + runner IP $myIp"
#endregion

# ============================================================================
#  7b. Postgres MI role + grants  (create the AAD principal for the API web
#      app's managed identity on the server, and grant DML on $PgDatabase).
#      Idempotent: safe to re-run. Requires the `az` user to be the server's
#      Microsoft Entra admin and `psql` on PATH.
# ============================================================================
#region 07b - postgres mi role + grants
Banner "Postgres MI role + grants"

# Resolve the API web app's MI object id if not already captured upstream.
if (-not $ApiPrincipalId) {
    $ApiPrincipalId = az webapp identity show -g $ResourceGroup -n $ApiApp --query principalId -o tsv
}
if (-not $ApiPrincipalId) { throw "Could not resolve API managed identity principalId for $ApiApp." }

# Admin UPN: explicit override wins, otherwise use the currently logged-in az user.
$adminUpn = if ($PgEntraAdminUpn) { $PgEntraAdminUpn } else { az account show --query user.name -o tsv }
if (-not $adminUpn) { throw "Could not determine Postgres Entra admin UPN (set `$PgEntraAdminUpn or `az login`)." }
Info "admin (psql user) : $adminUpn"
Info "api MI principalId: $ApiPrincipalId"
Info "target database   : $PgDatabase"

# Acquire an AAD access token scoped to Azure Database for PostgreSQL.
$pgToken = az account get-access-token --resource-type oss-rdbms --query accessToken -o tsv
if (-not $pgToken) { throw "Failed to acquire oss-rdbms access token (is `az login` current?)." }

# Build the SQL. Role creation is guarded so reruns don't fail. GRANTs are
# naturally idempotent. ALTER DEFAULT PRIVILEGES ensures future Alembic
# migrations carry forward to the MI without manual GRANTs.
$pgHost = "$PgServerName.postgres.database.azure.com"
$sql = @"
DO `$`$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$ApiApp') THEN
        PERFORM pgaadauth_create_principal_with_oid('$ApiApp', '$ApiPrincipalId', 'service', false, false);
        RAISE NOTICE 'Created AAD principal role %', '$ApiApp';
    ELSE
        RAISE NOTICE 'AAD principal role % already exists; skipping create', '$ApiApp';
    END IF;
END
`$`$;

GRANT CONNECT ON DATABASE "$PgDatabase" TO "$ApiApp";
GRANT USAGE ON SCHEMA public TO "$ApiApp";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "$ApiApp";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO "$ApiApp";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "$ApiApp";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "$ApiApp";
"@

try {
    $env:PGPASSWORD = $pgToken
    $sql | & psql "host=$pgHost port=5432 dbname=$PgDatabase user=$adminUpn sslmode=require" -v ON_ERROR_STOP=1 -X -q -f -
    if ($LASTEXITCODE -ne 0) { throw "psql exited with code $LASTEXITCODE while applying MI role + grants." }
}
finally {
    Remove-Item Env:\PGPASSWORD -ErrorAction SilentlyContinue
}
Info "postgres role '$ApiApp' ready with DML grants on $PgDatabase/public"
#endregion

# ============================================================================
#  8. Deploy API code  (reuses api-py/deploy.ps1: clean staging zip, no .env,
#     Oryx build, /healthz probe). CORS already set above -> -SkipCors.
# ============================================================================
#region 08 - deploy api
Banner "Deploy API code"
& "$AppsRoot/api-py/deploy.ps1" -ResourceGroup $ResourceGroup -ApiApp $ApiApp -SkipCors -TailSeconds 0 -HealthProbeAttempts 40
#endregion

# ============================================================================
#  9. Database migration  (alembic upgrade head against Postgres)
#     The app does NOT auto-create tables. Run once.
# ============================================================================
#region 09 - db migration
Banner "DB migration (alembic upgrade head)"
Push-Location "$AppsRoot/api-py"
if (-not (Test-Path ".venv")) { python -m venv .venv }
& ".venv/Scripts/python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
$env:DATABASE_URL = $DatabaseUrl
$env:DATABASE_SSL = "true"
$env:DATABASE_AUTH_MODE = "mixed"
& ".venv/Scripts/python.exe" -m alembic upgrade head
Remove-Item Env:\DATABASE_URL, Env:\DATABASE_SSL, Env:\DATABASE_AUTH_MODE -ErrorAction SilentlyContinue
Pop-Location
Info "migration applied"
#endregion

# ============================================================================
#  10. Deploy web code  (reuses web/deploy.ps1: Oryx npm install + next build).
#      -SkipApiCors so it doesn't re-add App Service CORS we cleared.
# ============================================================================
#region 10 - deploy web
Banner "Deploy web code"; & "$AppsRoot/web/deploy.ps1" -ResourceGroup $ResourceGroup -WebApp $WebApp -ApiApp $ApiApp `
    -ApiBaseUrl "https://$ApiApp.azurewebsites.net" -SkipApiCors -AuthMode easyauth -TailSeconds 0
#endregion

# ============================================================================
#  11. (Optional) Create a NATIVE MEMBER test user
#      Guests / personal accounts CANNOT get a custom api:// scope token
#      (AADSTS40016). A native member can.
# ============================================================================
#region 11 - test user
$TestUserUpn = $null; $TestUserPwd = $null
if ($CreateTestUser) {
    Banner "Create native test member"
    $defaultDomain = az rest --method get --url "https://graph.microsoft.com/v1.0/domains?`$select=id,isDefault" -o json |
        ConvertFrom-Json | Select-Object -ExpandProperty value | Where-Object { $_.isDefault } | Select-Object -First 1 -ExpandProperty id
    $TestUserUpn = "aitester@$defaultDomain"
    $TestUserPwd = "TcAi-" + ([guid]::NewGuid().ToString("N").Substring(0,8)) + "-Aa1!"
    $existing = az rest --method get --url "https://graph.microsoft.com/v1.0/users/$TestUserUpn" -o tsv 2>$null
    if (-not $existing) {
        $userBody = @{
            accountEnabled=$true; displayName="AI Concierge Tester"; mailNickname="aitester"
            userPrincipalName=$TestUserUpn
            passwordProfile=@{ forceChangePasswordNextSignIn=$false; password=$TestUserPwd }
        } | ConvertTo-Json
        $uf = New-TemporaryFile; $userBody | Set-Content $uf -Encoding utf8
        az rest --method post --url "https://graph.microsoft.com/v1.0/users" --headers "Content-Type=application/json" --body "@$uf" -o none
        Remove-Item $uf -Force
        Info "created $TestUserUpn  /  password: $TestUserPwd"
    } else { Info "$TestUserUpn already exists (password unchanged)" }
}
#endregion

# ============================================================================
#  12. VERIFY
# ============================================================================
#region 12 - verify
Banner "Verification"
$apiUrl = "https://$ApiApp.azurewebsites.net"
$webUrl = "https://$WebApp.azurewebsites.net"

# (a) API health (also proves the Entra JWKS loaded at startup).
$h = (Invoke-WebRequest "$apiUrl/healthz" -UseBasicParsing).StatusCode
Info "healthz -> $h  (expect 200)"

# (b) Protected endpoint rejects unauthenticated with the app's own 401.
try { Invoke-WebRequest "$apiUrl/api/sessions" -UseBasicParsing | Out-Null }
catch { Info "GET /api/sessions (no token) -> $($_.Exception.Response.StatusCode.value__)  (expect 401)" }

# (c) Web app serves.
$w = (Invoke-WebRequest $webUrl -UseBasicParsing -MaximumRedirection 0 -SkipHttpErrorCheck).StatusCode
Info "web root -> $w  (expect 200)"

# (d) Optional: full token round-trip without a browser (ROPC). Uses a TEMP
#     secret created and deleted just for the test.
if ($RunTokenTest -and $TestUserUpn -and $TestUserPwd) {
    Banner "End-to-end token test"
    $tmpSecret = az ad app credential reset --id $AppId --display-name "verify-temp" --years 1 --query password -o tsv
    Start-Sleep -Seconds 20   # allow the secret + user to propagate
    $body = @{
        grant_type="password"; client_id=$AppId; client_secret=$tmpSecret
        scope=$ApiScope; username=$TestUserUpn; password=$TestUserPwd
    }
    try {
        $tok = (Invoke-RestMethod -Method Post -Uri "https://login.microsoftonline.com/$TenantId/oauth2/v2.0/token" -Body $body).access_token
        $claims = ($tok.Split(".")[1]); $claims += "=" * ((4 - $claims.Length % 4) % 4)
        $c = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($claims.Replace('-','+').Replace('_','/'))) | ConvertFrom-Json
        Info "token aud=$($c.aud)  iss=$($c.iss)  scp=$($c.scp)  upn=$($c.preferred_username)"
        $r = Invoke-WebRequest "$apiUrl/api/sessions" -Headers @{ Authorization = "Bearer $tok" } -UseBasicParsing
        Info "GET /api/sessions WITH token -> $($r.StatusCode)  (expect 200) ✅ end-to-end OK"
    } catch {
        Write-Warning "token test failed: $($_.Exception.Message)"
    } finally {
        # Remove the temp secret — MSAL/JWT need NO secret in normal operation.
        $kid = az ad app credential list --id $AppId --query "[?displayName=='verify-temp'].keyId | [0]" -o tsv
        if ($kid) { az ad app credential delete --id $AppId --key-id $kid -o none 2>$null }
    }
}

Banner "DONE"
Write-Host "  Web : $webUrl" -ForegroundColor Green
Write-Host "  API : $apiUrl" -ForegroundColor Green
if ($TestUserUpn) { Write-Host "  Test sign-in: $TestUserUpn / $TestUserPwd" -ForegroundColor Green }
Write-Host "  Next: open the web URL, sign in with a NATIVE MEMBER account, send a chat message." -ForegroundColor Green
#endregion
