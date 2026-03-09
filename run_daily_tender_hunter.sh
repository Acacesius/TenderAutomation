#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
LOG_DIR="$PROJECT_DIR/logs"
STAMP="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/daily_hunter_runner_${STAMP}.log"

mkdir -p "$LOG_DIR"

cd "$PROJECT_DIR"

if [[ ! -f ".venv/bin/activate" ]]; then
  echo "Missing virtual environment: $PROJECT_DIR/.venv" | tee -a "$LOG_FILE"
  exit 1
fi

# shellcheck disable=SC1091
source ".venv/bin/activate"

python3 daily_tender_hunter.py "$@" 2>&1 | tee -a "$LOG_FILE"
