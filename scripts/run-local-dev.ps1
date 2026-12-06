$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$localData = Join-Path $env:LOCALAPPDATA 'BreakUpRadarLocal'
$databasePath = Join-Path $localData 'jobs.db'
$runtimeConfig = Join-Path $localData 'config.json'

New-Item -ItemType Directory -Force -Path $localData | Out-Null
if (-not (Test-Path -LiteralPath $runtimeConfig)) {
  Copy-Item -LiteralPath (Join-Path $repoRoot 'v2/config.feature.json') -Destination $runtimeConfig
}

$env:JOB_RADAR_DB = $databasePath
$env:JOB_BEEPER_COOKIE_SECURE = 'false'
$env:JOB_BEEPER_PUBLIC_ORIGIN = ''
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
Write-Host 'Job collection and external enrichment are disabled.'

Push-Location $repoRoot
try {
  python -m uvicorn v2.radar:app --host 127.0.0.1 --port 8001
} finally {
  Pop-Location
}
