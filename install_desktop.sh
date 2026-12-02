#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "${SCRIPT_DIR}/run.sh"

# Generate crisp app icon PNG
unset QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH
QT_QPA_PLATFORM=offscreen PYTHONPATH="${SCRIPT_DIR}" /usr/bin/python3 -c "
import sys
from pathlib import Path
from PyQt5.QtWidgets import QApplication
from worktrace.ui.icons import ensure_desktop_icon_file

app = QApplication(sys.argv)
p = ensure_desktop_icon_file(Path('${SCRIPT_DIR}/assets/icon.png'))
print('Icon ready:', p)
"

# Install ~/.local/bin/worktrace command
mkdir -p "${HOME}/.local/bin"
ln -sf "${SCRIPT_DIR}/run.sh" "${HOME}/.local/bin/worktrace"

# Install Ubuntu desktop application shortcut
mkdir -p "${HOME}/.local/share/applications"
cat > "${HOME}/.local/share/applications/worktrace.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=WorkTrace 工作迹
GenericName=工作记录与总结助手
Comment=后台自动记录工作活动并生成日报、周报、月报
Exec=${SCRIPT_DIR}/run.sh
Icon=${SCRIPT_DIR}/assets/icon.png
Terminal=false
Categories=Utility;Office;
Keywords=work;log;summary;report;tracker;日报;周报;月报;
StartupWMClass=worktrace
EOF

update-desktop-database "${HOME}/.local/share/applications" 2>/dev/null || true

echo "✅ 安装完成！"
echo "  - 可在 Ubuntu 应用菜单搜索「WorkTrace」打开（也可右键固定到左侧 Dock 栏）"
echo "  - 或在终端运行：worktrace  或  ${SCRIPT_DIR}/run.sh"
