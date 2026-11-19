#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KEY_FILE="${WEBSEARCH_ENTERPRISE_DB_KEY_FILE:-/workspace/key/enterprise_db_api.key}"

if [[ -z "${WEBSEARCH_AGENT_TOKEN:-}" && -r "$KEY_FILE" ]]; then
  export WEBSEARCH_AGENT_TOKEN
  WEBSEARCH_AGENT_TOKEN="$(<"$KEY_FILE")"
fi
if [[ -z "${WEBSEARCH_AGENT_TOKEN:-}" ]]; then
  echo "enterpriseDB Bearer key is missing: $KEY_FILE" >&2
  exit 1
fi

exec python3 "${SCRIPT_DIR}/enrich_enterprise_db.py" \
  --input-xlsx "${SCRIPT_DIR}/ocr_review_명함정리_샘플.xlsx" \
  --csv-dir "${SCRIPT_DIR}" \
  --output-xlsx "${SCRIPT_DIR}/ocr_review_명함정리_샘플_websearch_enriched.xlsx" \
  --progress-file "${SCRIPT_DIR}/enterprise_enrichment_progress.jsonl" \
  --base-url "${WEBSEARCH_AGENT_URL:-http://127.0.0.1:9101}" \
  --provider serper \
  --crawler auto \
  --respect-robots true \
  "$@"
