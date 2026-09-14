#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/scripts/common.sh"
PYTHON="$(find_python)"
exec "$PYTHON" "$ROOT/scripts/doctor.py" "$@"
