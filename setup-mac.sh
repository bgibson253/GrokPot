#!/bin/bash
# Prepare source dependencies; never start or restart GrokPot.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$ROOT/scripts/setup.sh" "$@"
