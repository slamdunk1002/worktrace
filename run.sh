#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Avoid Qt plugin conflicts when launched from Conda/ROS shells
unset QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH

# Prefer xcb (XWayland) when DISPLAY is present to avoid Qt5's qtwayland5
# QSocketNotifier threading warning and improve tray/window behavior on GNOME Wayland.
if [ -z "${QT_QPA_PLATFORM:-}" ] && [ -n "${DISPLAY:-}" ]; then
  export QT_QPA_PLATFORM=xcb
fi

PYTHON_BIN=""
for candidate in /usr/bin/python3 "$(command -v python3 || true)"; do
  if [ -n "${candidate}" ] && [ -x "${candidate}" ]; then
    if "${candidate}" -c "import PyQt5, PIL" 2>/dev/null; then
      PYTHON_BIN="${candidate}"
      break
    fi
  fi
done

if [ -z "${PYTHON_BIN}" ]; then
  echo "❌ 启动失败：未找到同时安装 PyQt5 与 Pillow 的 Python 3 解释器。" >&2
  echo "   请安装依赖后重试，例如：pip install -r ${SCRIPT_DIR}/requirements.txt" >&2
  echo "   或 Ubuntu 系统包：sudo apt install python3-pyqt5 python3-pil" >&2
  exit 1
fi

export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
exec "${PYTHON_BIN}" -m worktrace "$@"
