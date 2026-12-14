#!/usr/bin/env bash
# Build minimal Stage 5A tarball. From repo root: bash backend/scripts/azure/pack_stage5a_bundle.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
STAGE="$(mktemp -d)"
BACKEND="$STAGE/backend"
mkdir -p "$BACKEND/app" "$BACKEND/migrations" "$BACKEND/scripts/azure"
cp "$ROOT/backend/app/db.py" "$BACKEND/app/"
: > "$BACKEND/app/__init__.py"
cp "$ROOT/backend/migrations/"*.sql "$BACKEND/migrations/"
cp "$ROOT/backend/scripts/azure/stage5a_admin.py" "$ROOT/backend/scripts/azure/bootstrap_roles.sql" \
  "$BACKEND/scripts/azure/"
OUT="$ROOT/backend/scripts/azure/stage5a-bundle.tar.gz"
tar -czf "$OUT" -C "$STAGE" backend
rm -rf "$STAGE"
echo "Created $OUT"
echo "Azure SSH: cd /tmp && tar -xzf stage5a-bundle.tar.gz && mv backend vea-stage5a-backend"