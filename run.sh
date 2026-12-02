#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Avoid Qt plugin conflicts when launched from Conda/ROS shells
unset QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH

export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
exec /usr/bin/python3 -m worktrace "$@"
