#!/usr/bin/env bash
# Start AION with two catalog-verified free OpenRouter models; no paid fallback.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
if [[ -n "${OPENROUTER_API_KEY:-}" ]]; then
  export AION_API_KEY="$OPENROUTER_API_KEY"
elif [[ "${AION_API_URL:-https://openrouter.ai/api/v1}" != https://openrouter.ai/api/v1 ]]; then
  unset AION_API_KEY
fi
if [[ -z "${AION_API_KEY:-}" ]]; then
  read -r -s -p 'OpenRouter API key: ' AION_API_KEY </dev/tty
  printf '\n' >/dev/tty
  export AION_API_KEY
fi
[[ -n "$AION_API_KEY" ]] || { echo '[AION] Empty API key.' >&2; exit 2; }
export AION_PROVIDER=openai_compatible AION_API_URL=https://openrouter.ai/api/v1
export AION_FREE_ONLY=1 AION_DISABLE_REASONING=0 AION_REASONING_EFFORT=none
export AION_MAX_TOKENS="${AION_MAX_TOKENS:-1400}"
if [[ -n "${AION_PYTHON:-}" ]]; then
  PY="$AION_PYTHON"
elif [[ -x "$HOME/testenv/bin/python" ]]; then
  PY="$HOME/testenv/bin/python"
else
  PY="$(command -v python3 || command -v python)"
fi
export AION_PYTHON="$PY"
PAIR="$("$PY" - <<'PY'
import os
import socket
import sys
from tools.select_free_openrouter_model import catalog_candidates

try:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('127.0.0.1', 8080))
except OSError:
    sys.exit('[AION] Port 8080 is in use or unavailable; no process stopped.')
try:
    catalog = catalog_candidates(os.environ['AION_API_KEY'])
except Exception:
    sys.exit('[AION] Cannot establish current zero-price catalog; no model called.')
preferred = ['nvidia/nemotron-3-ultra-550b-a55b:free', 'particle-ai/particle-1:free']
selected = []
for model in preferred + catalog:
    if model not in catalog:
        continue
    if model.split('/', 1)[0] in {m.split('/', 1)[0] for m in selected}:
        continue
    selected.append(model)
    if len(selected) == 2:
        break
if len(selected) != 2:
    sys.exit('[AION] Two eligible free model IDs from different authors not found.')
print(','.join(selected))
PY
)"
export AION_MODELS="$PAIR" AION_MODEL="${PAIR%%,*}"
printf '[AION] Catalog-verified free models: %s\n' "$AION_MODELS"
printf '[AION] Live availability is checked by the actual user request.\n'
exec bash "$ROOT/start_app.sh"
