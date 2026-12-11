#!/usr/bin/env bash
# Reproduce the full device-tree service verification.
#
#   ./scripts/verify.sh [output_dir] [port]
#
# - regenerates the good/bad/20k-node corpus into <output_dir>/corpus
# - starts the service with an isolated data dir under <output_dir>
# - runs the end-to-end suite (bad streams, 48 derivations, volume/RSS
#   limits, snapshot downloads, restart persistence checks)
# - writes a machine-readable summary to <output_dir>/summary.json
#
# Default output dir honours $SOLO_CHECK_OUTPUT_DIR, else a fresh mktemp dir.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-${SOLO_CHECK_OUTPUT_DIR:-$(mktemp -d /tmp/solo-check.XXXXXXXX)}}"
PORT="${2:-8099}"
mkdir -p "$OUT"
CORPUS="$OUT/corpus"
DATA="$OUT/data"
LOG="$OUT/server.log"

echo "[1/5] output dir: $OUT"
rm -rf "$CORPUS" "$DATA"
mkdir -p "$CORPUS" "$DATA"

echo "[2/5] generating corpus (good + 24 bad + 20k-node base + 48 patches)"
python3 -m tests.make_corpus "$CORPUS" | tee "$OUT/corpus-build.log"
python3 -m tests.make_derivation_set "$CORPUS" | tee -a "$OUT/corpus-build.log"

echo "[3/5] starting service on port $PORT (data=$DATA)"
DTS_DATA_DIR="$DATA" DTS_PORT="$PORT" python3 -m app.server >"$LOG" 2>&1 &
SRV_PID=$!
trap 'kill "$SRV_PID" 2>/dev/null || true' EXIT

# wait for health
for _ in $(seq 1 50); do
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then break; fi
  sleep 0.2
done
curl -fsS "http://127.0.0.1:$PORT/health"

echo "[4/5] running end-to-end suite"
set +e
python3 -m tests.test_e2e --base-url "http://127.0.0.1:$PORT" \
    --corpus "$CORPUS" --out-dir "$OUT" | tee "$OUT/e2e.log"
RC=${PIPESTATUS[0]}
set -e

echo "[5/5] collecting volume/RSS summary"
python3 - "$PORT" "$OUT" <<'PY'
import json, sys, urllib.request
port, out = sys.argv[1], sys.argv[2]
def get(path):
    with urllib.request.urlopen("http://127.0.0.1:%s%s" % (port, path), timeout=10) as r:
        return json.loads(r.read())
summary = {"volume": get("/volume"), "stats": get("/stats"),
           "pids": get("/pids")}
with open(out + "/summary.json", "w") as fh:
    json.dump(summary, fh, indent=2)
print(json.dumps(summary, indent=2))
PY

if [ "$RC" -eq 0 ]; then
  echo "VERIFY OK (details in $OUT)"
else
  echo "VERIFY FAILED (see $OUT/e2e.log and $OUT/server.log)"
fi
exit "$RC"
