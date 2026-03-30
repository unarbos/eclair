#!/bin/bash
# Run Eclair API server
# Usage: bash scripts/run_api.sh

set -e
cd "$(dirname "$0")/.."

uvicorn api.server:app --host 0.0.0.0 --port ${API_PORT:-3710}
