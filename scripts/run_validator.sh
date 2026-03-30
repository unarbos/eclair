#!/bin/bash
# Run Eclair validator with PM2
# Usage: bash scripts/run_validator.sh

set -e
cd "$(dirname "$0")/.."

# Install deps
pip install -e . --quiet 2>&1

# Run
eclair
