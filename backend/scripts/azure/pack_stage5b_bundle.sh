#!/usr/bin/env bash
# Stage 5B smoke bundle — explicit allowlist. From repo root:
#   bash backend/scripts/azure/pack_stage5b_bundle.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
SRC="$ROOT/backend"
STAGE="$(mktemp -d)"
BACKEND="$STAGE/backend"
mkdir -p "$BACKEND"

while IFS= read -r -d '' f; do
  rel="${f#"$SRC"/}"
  mkdir -p "$BACKEND/$(dirname "$rel")"
  cp "$f" "$BACKEND/$rel"
done < <(find "$SRC/app" -name '*.py' -not -path '*/__pycache__/*' -print0)

for f in "$SRC/migrations/"*.sql; do
  [ -f "$f" ] || continue
  cp "$f" "$BACKEND/migrations/"
done
mkdir -p "$BACKEND/scripts/azure"
cp "$SRC/scripts/azure/stage5b_smoke.py" "$BACKEND/scripts/azure/"

mkdir -p "$BACKEND/config/studies"
cp "$SRC/config/studies/stage5b-smoke.json" "$BACKEND/config/studies/"
cp "$SRC/config/studies/stage5b-smoke-participants.json" "$BACKEND/config/studies/"

OUT="$ROOT/backend/scripts/azure/stage5b-bundle.tar.gz"
tar -czf "$OUT" -C "$STAGE" backend
rm -rf "$STAGE"

if tar -tzf "$OUT" | grep -qE 'tokens|pilot-study|\.tar\.gz|\.env|stage5a|__pycache__'; then
  echo "bundle failed policy check" >&2
  exit 1
fi
echo "Created $OUT"
tar -tzf "$OUT" | wc -l | xargs echo "paths:"