#!/usr/bin/env bash
# PAPA NET Git Terminal bootstrap entry point (devcontainer postCreate/postStart command).
# All logic lives in bootstrap.py so it can be syntax-checked and unit tested.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$here/bootstrap.py"
