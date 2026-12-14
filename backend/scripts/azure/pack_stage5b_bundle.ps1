# Stage 5B smoke bundle for /tmp — explicit allowlist only.
# From repo root:  .\backend\scripts\azure\pack_stage5b_bundle.ps1

$ErrorActionPreference = "Stop"
$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..\..")
$backendSrc = Join-Path $repoRoot "backend"
$stage = Join-Path $env:TEMP "vea-stage5b-pack"
$backend = Join-Path $stage "backend"

Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue

function Copy-Relative($relativePath) {
    $src = Join-Path $backendSrc $relativePath
    if (-not (Test-Path $src)) {
        throw "missing allowlisted path: backend/$relativePath"
    }
    $dest = Join-Path $backend $relativePath
    $destDir = Split-Path $dest -Parent
    New-Item -ItemType Directory -Force -Path $destDir | Out-Null
    Copy-Item $src $dest -Force
}

# Application code (smoke + optional private-port /health via uvicorn — no config/tokens).
Get-ChildItem (Join-Path $backendSrc "app") -Recurse -Filter "*.py" -File |
    Where-Object { $_.FullName -notmatch "\\__pycache__\\" } |
    ForEach-Object {
        $rel = $_.FullName.Substring($backendSrc.Length + 1) -replace "\\", "/"
        Copy-Relative $rel.Replace("/", "\")
    }

# Schema shipped with the app (read-only at runtime).
Get-ChildItem (Join-Path $backendSrc "migrations") -Filter "*.sql" -File | ForEach-Object {
    Copy-Relative ("migrations\" + $_.Name)
}

# Smoke runner only (no stage5a_admin, no archives).
Copy-Relative "scripts\azure\stage5b_smoke.py"

# Non-sensitive Stage 5B study fixtures (smoke participants are provisioned in DB, not listed here).
Copy-Relative "config\studies\stage5b-smoke.json"
Copy-Relative "config\studies\stage5b-smoke-participants.json"

$out = Join-Path $repoRoot "backend\scripts\azure\stage5b-bundle.tar.gz"
if (Test-Path $out) { Remove-Item $out }
Push-Location $stage
tar -czf $out backend
Pop-Location

$entries = tar -tzf $out
$forbidden = @(
    "tokens",
    "pilot-study",
    "\.tar\.gz",
    "\.env",
    "stage5a",
    "__pycache__",
    "\\.pyc"
)
foreach ($pattern in $forbidden) {
    $hits = $entries | Where-Object { $_ -match $pattern }
    if ($hits) {
        $hits | ForEach-Object { Write-Host "FORBIDDEN: $_" }
        throw "bundle failed policy check (pattern: $pattern)"
    }
}

Write-Host "Created $out"
Write-Host ("{0} paths in archive" -f ($entries | Measure-Object).Count)
Write-Host "Policy check: no tokens, pilot study files, bundles, or .env."