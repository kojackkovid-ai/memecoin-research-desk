#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
python3 desk.py
exec python3 dashboard.py
