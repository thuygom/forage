#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KEY_FILE="${WEBSEARCH_ENTERPRISE_DB_KEY_FILE:-/workspace/key/enterprise_db_api.key}"

if [[ -z "${WEBSEARCH_AGENT_TOKEN:-}" && -r "$KEY_FILE" ]]; then
  export WEBSEARCH_AGENT_TOKEN
  WEBSEARCH_AGENT_TOKEN="$(<"$KEY_FILE")"
fi
EXECUTE=false
for ARG in "$@"; do
  [[ "$ARG" == "--execute" ]] && EXECUTE=true
done
if [[ "$EXECUTE" == true && -z "${WEBSEARCH_AGENT_TOKEN:-}" ]]; then
  echo "bizNoFinder Bearer key is missing: $KEY_FILE" >&2
  exit 1
fi

exec python3 "${SCRIPT_DIR}/evaluate_biz_no_finder.py" "$@"
