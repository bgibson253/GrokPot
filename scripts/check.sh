#!/bin/bash
# Aggregate all named steps. Exit 0 clean, 1 new failure, 2 known baseline only.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
source "$ROOT/scripts/common.sh"
RESULT=0
run_step() {
  local name="$1" status
  shift
  echo "==> $name"
  "$@"
  status=$?
  if [ "$status" -eq 0 ]; then
    echo "PASS: $name"
  elif [ "$name" = "backend pytest" ] && [ "$status" -eq 2 ]; then
    echo "KNOWN BASELINE: $name (exit 2)"
    if [ "$RESULT" -eq 0 ]; then RESULT=2; fi
  else
    echo "FAIL: $name (exit $status)" >&2
    RESULT=1
  fi
}
shell_syntax() {
  local path status=0
  for path in setup-mac.sh update-mac.sh scripts/*.sh; do
    if ! bash -n "$path"; then echo "Shell syntax failed: $path" >&2; status=1; fi
  done
  return "$status"
}
run_step "shell syntax" shell_syntax
run_step "Node/npm preflight" node_preflight
run_step "version alignment" node scripts/version-sync.mjs --check
run_step "vendored skill integrity" node scripts/skills-verify.mjs
run_step "release configuration" node scripts/release-config.mjs
run_step "launcher and packaging tests" node --test scripts/tests/test_release_hooks.cjs scripts/tests/test_package_release.cjs
if PYTHON="$(find_python)"; then
  export PYTHONDONTWRITEBYTECODE=1
  run_step "tooling tests" "$PYTHON" -m unittest discover -s scripts/tests -v
  run_step "legacy tool declarations" "$PYTHON" scripts/tool-lint.py backend/agentdesk/tooldocs
  run_step "strict tool examples" "$PYTHON" scripts/tool-lint.py --strict examples/tools
  run_step "backend pytest" "$PYTHON" scripts/check_backend.py
else
  echo "FAIL: Python preflight" >&2
  RESULT=1
fi
run_step "frontend typecheck" npm run typecheck
run_step "frontend lint" npm run lint
case "$RESULT" in
  0) echo "CHECK PASSED: all steps succeeded." ;;
  2) echo "CHECK BASELINE ONLY: known backend failures remain; see the named cases above." ;;
  *) echo "CHECK FAILED: one or more named steps failed; baseline exceptions do not hide other failures." >&2 ;;
esac
exit "$RESULT"
