# Build a minimal Stage 5A tarball for upload to Azure SSH /tmp.
# Run from repo root:  .\backend\scripts\azure\pack_stage5a_bundle.ps1

$ErrorActionPreference = "Stop"
$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..\..")
$stage = Join-Path $env:TEMP "vea-stage5a-pack"
$backend = Join-Path $stage "backend"

Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path (Join-Path $backend "app") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $backend "migrations") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $backend "scripts\azure") | Out-Null

Copy-Item (Join-Path $repoRoot "backend\app\db.py") (Join-Path $backend "app\db.py")
New-Item -ItemType File -Force -Path (Join-Path $backend "app\__init__.py") | Out-Null
Copy-Item (Join-Path $repoRoot "backend\migrations\*") (Join-Path $backend "migrations\")
Copy-Item (Join-Path $repoRoot "backend\scripts\azure\stage5a_admin.py") (Join-Path $backend "scripts\azure\")
Copy-Item (Join-Path $repoRoot "backend\scripts\azure\bootstrap_roles.sql") (Join-Path $backend "scripts\azure\")

$out = Join-Path $repoRoot "backend\scripts\azure\stage5a-bundle.tar.gz"
if (Test-Path $out) { Remove-Item $out }
Push-Location $stage
tar -czf $out backend
Pop-Location

Write-Host "Created $out"
Write-Host "On Azure SSH:"
Write-Host "  cd /tmp && tar -xzf stage5a-bundle.tar.gz && mv backend vea-stage5a-backend"
Write-Host "  export PYTHONPATH=/tmp/vea-pg-packages:/tmp/vea-stage5a-backend"