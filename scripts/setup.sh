#!/bin/bash
# Dependency preparation only; never launches/restarts GrokPot or installs system tools.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
source "$ROOT/scripts/common.sh"
STEP="argument validation"
trap 'status=$?; echo "FAILED: $STEP (exit $status). Correct the error above and rerun bash setup-mac.sh; completed dependencies are reused." >&2; exit "$status"' ERR
fail() { echo "$*" >&2; return 1; }
CHECK_ONLY=0
case "${1:-}" in
  "") ;;
  --check-only) CHECK_ONLY=1; shift ;;
  --help) echo "Usage: bash setup-mac.sh [--check-only] (also: bash update-mac.sh). --check-only validates installed prerequisites/dependencies without writing files or accessing the network."; exit 0 ;;
  *) echo "Unknown option. Use --help." >&2; exit 2 ;;
esac
if [ "$#" -ne 0 ]; then echo "Unexpected arguments. Use --help." >&2; exit 2; fi
STEP="Node/npm preflight"
node_preflight
STEP="Python preflight"
PYTHON="$(find_python)"
echo "==> Using $PYTHON ($("$PYTHON" --version))"
STEP="dependency manifests"
for manifest in package.json package-lock.json frontend/package.json frontend/package-lock.json backend/requirements.txt backend/requirements.lock; do
  if [ ! -f "$manifest" ]; then fail "Missing $manifest. Restore the complete source bundle before setup."; fi
done

STEP="backend virtual environment"
if [ -e backend/.venv ] || [ -L backend/.venv ]; then
  if [ -L backend/.venv ] || ! backend/.venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3,10) or sys.prefix == sys.base_prefix)' 2>/dev/null; then
    fail "backend/.venv is not a working Python 3.10+ virtual environment. Preserve it by moving it aside, then rerun setup. It has not been deleted."
  fi
elif [ "$CHECK_ONLY" -eq 1 ]; then
  fail "Missing backend/.venv. Run bash setup-mac.sh."
else
  "$PYTHON" -m venv backend/.venv
fi
PYTHON="$ROOT/backend/.venv/bin/python"
CONSTRAINT_ARGS=()
CHECK_ARGS=(backend/requirements.txt)
if "$PYTHON" -c 'import platform,sys; sys.exit(not (sys.platform == "darwin" and platform.machine() == "arm64" and sys.version_info[:2] == (3,11)))'; then
  CONSTRAINT_ARGS=(-c backend/requirements.lock)
  CHECK_ARGS+=(backend/requirements.lock)
  echo "==> Using verified macOS arm64 / Python 3.11 dependency constraints"
else
  echo "NOTE: requirements.lock is scoped to macOS arm64 / Python 3.11. This environment uses requirements.txt ranges; resolution is not fully pinned."
fi
STEP="Python dependency check/install"
if ! "$PYTHON" scripts/dependencies.py "${CHECK_ARGS[@]}"; then
  if [ "$CHECK_ONLY" -eq 1 ]; then fail "Python dependencies need repair. Run bash setup-mac.sh."; fi
  "$PYTHON" -m pip install --disable-pip-version-check -r backend/requirements.txt "${CONSTRAINT_ARGS[@]}"
  "$PYTHON" scripts/dependencies.py "${CHECK_ARGS[@]}"
fi
STEP="Python dependency consistency (pip check)"
"$PYTHON" -m pip --disable-pip-version-check check

STEP="Node dependency check/install"
# Include both manifests, lockfiles, and toolchain/platform in the cache identity.
FINGERPRINT="$(node - <<'JS'
const fs = require('fs'), crypto = require('crypto');
const hash = crypto.createHash('sha256');
for (const path of ['package.json','package-lock.json','frontend/package.json','frontend/package-lock.json']) hash.update(fs.readFileSync(path));
hash.update(process.version + process.platform + process.arch + require("child_process").execFileSync("npm", ["--version"], {encoding: "utf8"}));
console.log(hash.digest('hex'));
JS
)"
STAMP="node_modules/.agentdesk-setup-fingerprint"
NODE_READY=0
if [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$FINGERPRINT" ] &&
    npm ls --all --offline >/dev/null 2>&1 && npm --prefix frontend ls --all --offline >/dev/null 2>&1 &&
    node scripts/electron-check.cjs >/dev/null 2>&1; then
  NODE_READY=1
fi
if [ "$NODE_READY" -eq 1 ]; then
  echo "==> Node dependencies unchanged; no install needed"
elif [ "$CHECK_ONLY" -eq 1 ]; then
  fail "Node dependency state is missing/stale. Run bash setup-mac.sh (lockfile-based npm ci)."
else
  # Root postinstall runs npm --prefix frontend ci; both lockfiles remain authoritative.
  npm ci --no-audit --no-fund
  npm ls --all --offline >/dev/null
  npm --prefix frontend ls --all --offline >/dev/null
  STEP="Electron binary installation"
  # Electron 44 downloads lazily. Install explicitly only in normal setup;
  # check-only must never import electron, whose entry point can download.
  node node_modules/electron/install.js
  node scripts/electron-check.cjs
  printf '%s\n' "$FINGERPRINT" > "$STAMP"
fi
if [ "$CHECK_ONLY" -eq 0 ]; then
  STEP="frontend build"
  npm run build
fi
STEP="offline environment doctor"
"$PYTHON" scripts/doctor.py --environment-only
echo "Preparation complete. Provider configuration/sign-in/quota are not checked. Use npm run doctor -- --config /path/to/settings-copy.json for offline configuration diagnostics."
if [ "$CHECK_ONLY" -eq 0 ]; then echo "Start GrokPot yourself with npm start when ready. Nothing was launched or restarted."; fi
