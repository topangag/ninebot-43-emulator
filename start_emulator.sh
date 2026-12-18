#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ $# -eq 0 ]; then
    exec python3 -m emulator.cli --gui
else
    exec python3 -m emulator.cli --gui "$@"
fi
