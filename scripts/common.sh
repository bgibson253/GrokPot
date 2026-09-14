#!/bin/bash
# Shared by the root wrappers. No app imports, installs, or live-data access here.
export PYTHONDONTWRITEBYTECODE=1
export npm_config_update_notifier=false
export npm_config_logs_max=0
find_python() {
  if [ -n "${AGENTDESK_PYTHON:-}" ]; then
    if "$AGENTDESK_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
      printf '%s\n' "$AGENTDESK_PYTHON"; return 0
    fi
    echo "AGENTDESK_PYTHON must name an executable Python 3.10+ (one path, no arguments)." >&2
    return 1
  fi
  for candidate in "$ROOT/backend/.venv/bin/python" python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
      command -v "$candidate"; return 0
    fi
  done
  echo "Python 3.10+ is required. Install it yourself, then set AGENTDESK_PYTHON=/absolute/path/to/python3 and rerun." >&2
  return 1
}

node_preflight() {
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1 ||
      ! node -e 'const [major,minor] = process.versions.node.split(".").map(Number); process.exit(major > 22 || (major === 22 && minor >= 12) ? 0 : 1)'; then
    echo "Node 22.12+ with npm is required. Select an installed Node 22.12+ (see .nvmrc) and rerun. No system software is installed automatically." >&2
    return 1
  fi
}
