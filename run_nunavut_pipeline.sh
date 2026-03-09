#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

STAMP="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/pipeline_$STAMP.log"

cd "$PROJECT_DIR"

if [[ -f ".venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source ".venv/bin/activate"
fi

{
  echo "=== Nunavut tender pipeline start: $(date) ==="

  echo
  echo "--- sync current listings ---"
  python3 nunavut_tenders_pipeline.py sync-list

  echo
  echo "--- crawl broader history index ---"
  python3 crawl_nunavut_history.py --max-pages 250 || true

  echo
  echo "--- harvest open tenders ---"
  python3 nunavut_tenders_pipeline.py sync-details --section open --limit 40

  echo
  echo "--- harvest unawarded tenders ---"
  python3 nunavut_tenders_pipeline.py sync-details --section unawarded --limit 40

  echo
  echo "--- harvest awarded tenders ---"
  python3 nunavut_tenders_pipeline.py sync-details --section awarded --limit 20

  echo
  echo "--- export csvs ---"
  python3 nunavut_tenders_pipeline.py export

  echo
  echo "--- rank open tenders ---"
  python3 rank_tenders.py --section open

  echo
  echo "--- summary ---"
  python3 nunavut_tenders_pipeline.py summary

  echo
  echo "=== Nunavut tender pipeline end: $(date) ==="
} | tee "$LOG_FILE"
