$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$localData = Join-Path $env:LOCALAPPDATA 'BreakUpRadarLocal'
$databasePath = Join-Path $localData 'jobs.db'
$runtimeConfig = Join-Path $localData 'config.json'
$betterAuthDbPath = Join-Path $localData 'better-auth.db'
$betterAuthSecretPath = Join-Path $localData 'better-auth.secret'
$smtpCredentialPath = Join-Path $localData 'oci-smtp.credential.xml'
$betterAuthDirectory = Join-Path $repoRoot 'auth-better'

New-Item -ItemType Directory -Force -Path $localData | Out-Null
if (-not (Test-Path -LiteralPath $runtimeConfig)) {
  Copy-Item -LiteralPath (Join-Path $repoRoot 'v2/config.feature.json') -Destination $runtimeConfig
}

$env:JOB_RADAR_DB = $databasePath
$env:JOB_BEEPER_AUTH_BACKEND = 'better-auth'
$env:JOB_BEEPER_BETTER_AUTH_DB = $betterAuthDbPath
$env:JOB_BEEPER_BETTER_AUTH_HOST = '127.0.0.1'
$env:JOB_BEEPER_BETTER_AUTH_PORT = '8002'
$env:JOB_BEEPER_BETTER_AUTH_BASE_URL = 'http://127.0.0.1:8001'
$env:BETTER_AUTH_SECRET = ''
if (-not (Test-Path -LiteralPath $betterAuthSecretPath)) {
  $secretBytes = New-Object byte[] 48
  [System.Security.Cryptography.RandomNumberGenerator]::Fill($secretBytes)
  [System.IO.File]::WriteAllText($betterAuthSecretPath, [Convert]::ToBase64String($secretBytes))
}
$env:BETTER_AUTH_SECRET = (Get-Content -LiteralPath $betterAuthSecretPath -Raw).Trim()
$env:JOB_BEEPER_COOKIE_SECURE = 'false'
$env:JOB_BEEPER_PUBLIC_ORIGIN = ''
$env:JOB_BEEPER_SMTP_HOST = ''
$env:JOB_BEEPER_SMTP_PORT = '587'
$env:JOB_BEEPER_SMTP_FROM = ''
$env:JOB_BEEPER_SMTP_USERNAME = ''
$env:JOB_BEEPER_SMTP_PASSWORD = ''
if (Test-Path -LiteralPath $smtpCredentialPath) {
  try {
    $smtpCredential = Import-Clixml -LiteralPath $smtpCredentialPath
    if ($smtpCredential -isnot [System.Management.Automation.PSCredential]) {
      throw 'The local SMTP credential file is not a Windows credential.'
    }
    $env:JOB_BEEPER_SMTP_HOST = 'smtp.email.ap-mumbai-1.oci.oraclecloud.com'
    $env:JOB_BEEPER_SMTP_FROM = 'noreply@notification.ap-mumbai-1.oci.oraclecloud.com'
    $env:JOB_BEEPER_SMTP_USERNAME = $smtpCredential.UserName
    $env:JOB_BEEPER_SMTP_PASSWORD = $smtpCredential.GetNetworkCredential().Password
  } catch {
    throw "Could not read the local OCI SMTP credential. Run scripts/configure-local-smtp.ps1 as the same Windows user. $($_.Exception.Message)"
  }
}
$env:JOB_BEEPER_ENABLE_GLOBAL_ATS_DISCOVERY = 'false'
$env:JOB_BEEPER_FEATURE_DEMO = 'false'
$env:CLERK_PUBLISHABLE_KEY = ''
$env:CLERK_SECRET_KEY = ''
$env:CLERK_AUTHORIZED_PARTIES = ''
$env:GOOGLE_OAUTH_CLIENT_ID = ''
$env:GOOGLE_OAUTH_CLIENT_SECRET = ''
$env:GOOGLE_OAUTH_REDIRECT_URI = ''
$env:POSTHOG_BROWSER_ENABLED = 'false'
$env:POSTHOG_PROJECT_TOKEN = ''
$env:POSTHOG_HOST = ''
$env:GEMINI_API_KEY = ''
$env:GEMINI_EXTRACTION_ENABLED = 'false'
$env:GEMINI_MATCHER_ENABLED = 'false'
$env:LLM_ROUTER_ENABLED = 'false'
$env:LLM_ROUTER_MATCHER_ENABLED = 'false'
$env:GROQ_API_KEY = ''
$env:OPENROUTER_API_KEY = ''
$env:NVIDIA_API_KEY = ''
$env:JOB_BEEPER_NAUKRI_RELAY_MODE = 'off'

Write-Host 'Local Job Radar: http://127.0.0.1:8001/dashboard/'
Write-Host "Local database: $databasePath"
Write-Host 'Authentication: Better Auth (isolated local database)'
Write-Host 'Job collection and external enrichment are disabled.'

$nodeCommand = Get-Command node -ErrorAction Stop
$betterAuthProcess = $null
$betterAuthStdout = Join-Path $localData 'better-auth.stdout.log'
$betterAuthStderr = Join-Path $localData 'better-auth.stderr.log'
if (-not (Test-Path -LiteralPath (Join-Path $betterAuthDirectory 'node_modules\better-auth'))) {
  throw "Better Auth dependencies are missing. Run npm ci in $betterAuthDirectory and start local development again."
}

Push-Location $repoRoot
try {
  $betterAuthProcess = Start-Process -FilePath $nodeCommand.Source `
    -ArgumentList 'server.mjs' `
    -WorkingDirectory $betterAuthDirectory `
    -PassThru `
    -WindowStyle Hidden `
    -RedirectStandardOutput $betterAuthStdout `
    -RedirectStandardError $betterAuthStderr

  $betterAuthReady = $false
  for ($attempt = 0; $attempt -lt 120; $attempt++) {
    if ($betterAuthProcess.HasExited) {
      throw "Better Auth stopped during startup. See $betterAuthStderr"
    }
    try {
      $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8002/__health' -TimeoutSec 1
      if ($health.status -eq 'ok') { $betterAuthReady = $true; break }
    } catch { }
    Start-Sleep -Milliseconds 250
  }
  if (-not $betterAuthReady) { throw "Better Auth did not become ready. See $betterAuthStderr" }

  python -m uvicorn v2.radar:app --host 127.0.0.1 --port 8001
} finally {
  if ($betterAuthProcess -and -not $betterAuthProcess.HasExited) {
    Stop-Process -Id $betterAuthProcess.Id -Force -ErrorAction SilentlyContinue
  }
  Pop-Location
}
